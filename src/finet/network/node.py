"""Fi.Net P2P host — asyncio TCP mesh with DHT, gossip, mDNS."""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import os
import secrets
import socket
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from finet.core import devices_mesh, transport_crypto as tcrypto
from finet.core.account import EMPTY_CLEARS_PROFILE_FIELDS, Account
from finet.core.config import (
    BOOTSTRAP_PEERS,
    DEFAULT_DHT_NETWORK,
    DEFAULT_TCP_PORT,
    DEFAULT_TRANSPORT_MODE,
    DHT_NETWORK_CUSTOM,
    DHT_NETWORK_MAINLINE,
    MAX_PACKET_BYTES,
    MAX_PACKETS_PER_SEC,
    MAX_PEERS,
    PACKET_BURST,
    RATE_LIMIT_STRIKES,
    RELAY_TEMP_MAX_BYTES,
    RELAY_TEMP_MIN_KEEP_SECONDS,
    RELAY_TEMP_TTL_SECONDS,
    UDP_MAX_PACKETS_PER_SEC,
    UDP_PACKET_BURST,
    MESH_TOPIC_BAYEVERY,
    NAT_MAPPING_LIFETIME,
    PROTOCOL_BOARD,
    PROTOCOL_SERVER,
    PROTOCOL_SIGNALING,
    PROTOCOL_SYNC,
    PROTOCOL_T2T,
    SERVER_CHUNK_BYTES,
    SERVER_CHUNK_LIMIT_BYTES,
    SERVER_CHUNK_MAX_BYTES,
    SERVER_CHUNK_MIN_BYTES,
    SERVER_INLINE_ACCEPT_BYTES,
    STUN_SERVERS,
    TEMP_DIR,
    TRANSPORT_AUTO,
    TRANSPORT_BOOTSTRAP,
    TRANSPORT_CONNECTIONS,
    TRANSPORT_DHT,
    TRANSPORT_MODES,
    TRANSPORT_SERVER,
    lan_udp_port,
)
from finet.network import netif
from finet.network.dht import DHTStore, canonical_record, key_owner
from finet.network.gossip import GossipHub, sign_envelope, verify_envelope
from finet.network.lan import LANDiscovery
from finet.network.mainline_dht import (
    FINET_CHANNEL,
    FINET_CHANNEL_ID,
    MainlineRendezvous,
    bootstrap_infohash,
    bootstrap_key,
    mesh_infohash,
    nid_infohash,
    network_infohash,
    relay_infohash,
    server_infohash,
)
from finet.network.presence import presence_counts
from finet.network.protocols import (
    HELLO_MAX_BYTES,
    PacketTooLarge,
    encode_packet,
    lift_read_limit,
    read_packet,
    write_packet,
)
from finet.storage.files import safe_filename
from finet.network.protocols import field as field_proto
from finet.network.protocols import server as srv_proto
from finet.network.relay import (
    MAX_RELAY_HOPS,
    PROTOCOL_RELAY,
    ROLE_DIRECT,
    ROLE_RELAYED,
    ROLE_UNKNOWN,
    RelayPeer,
    RelayService,
    classify_role,
    relay_candidates,
    relay_key,
    relay_path_for,
    relay_path_key,
)
from finet.network.stun import discover_mapped_address, stun_servers_from_env
from finet.services.screen_service import (
    SCREEN_KINDS,
    ScreenRelayHost,
    audio_label_list,
    can_broadcast,
    describe_share,
    screen_enabled,
    screen_state_payload,
)

logger = logging.getLogger("finet.node")
MAX_UDP_PACKET_BYTES = 60_000
#: Concurrent sockets one address may hold in the handshake stage.  Without it a
#: single host opened as many sockets as the peer table allows and kept them
#: alive by sending one byte per read timeout, which denied service to everyone
#: else without ever completing a handshake.
MAX_HANDSHAKES_PER_IP = 8
#: Sockets in the handshake stage across *all* addresses.  The per-address cap
#: alone does not stop a botnet: each host stays under it while together they
#: hold every handshake slot and buffer a hello each.
MAX_HANDSHAKES_TOTAL = 64
#: How far a signed hello's timestamp may be from our clock.  A captured hello
#: replayed later (to push the real peer off its connection slot) is refused.
HELLO_MAX_SKEW = 600.0
#: Virtual peers standing in for nodes reached through a relay.  The cap keeps a
#: stream of ``deliver`` packets with fresh nIDs from growing the table forever.
MAX_RELAY_PEERS = 512
#: Gossip older than this (or from the future) is not a live message: a signed
#: entry captured today could otherwise be re-injected after the dedup window.
GOSSIP_MAX_AGE = 24 * 3600.0
GOSSIP_MAX_FUTURE = 600.0

#: Address ranges treated as "local" for UDP relay decisions.  A datagram from
#: these cannot be relayed beyond the local network, so relaying it is not an
#: amplification risk.  Kept explicit: ``not ip.is_global`` would also trust
#: carrier-grade NAT and the reserved/documentation ranges, which are reachable
#: by an attacker and must therefore go through the "known sender" gate.
_LAN_V4 = tuple(
    ipaddress.ip_network(net)
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
_LAN_V6 = ipaddress.ip_network("fc00::/7")

#: Metadata a chunk of a room upload carries.  It is copied onto every relayed
#: chunk and onto the message the transfer ends in.
_CHUNK_META_FIELDS = (
    "name", "is_photo", "is_video", "is_gif", "sender", "sender_nid",
    "sender_snpid", "body", "color", "n_font", "m_font",
    "duration", "width", "height", "id", "ts", "size", "chan",
)


def _declared_chunk_size(payload: Dict[str, Any]) -> int:
    """The chunk size a transfer declares, or 0 when it is not acceptable.

    Receivers place chunk N at ``N * chunk_size``, so the value is checked
    against fixed bounds instead of being trusted.  Senders that predate the
    field used ``SERVER_CHUNK_BYTES`` of their own version, which is why the
    default is the local constant.
    """
    try:
        size = int(payload.get("chunk_size") or SERVER_CHUNK_BYTES)
    except (TypeError, ValueError):
        return 0
    if SERVER_CHUNK_MIN_BYTES <= size <= SERVER_CHUNK_LIMIT_BYTES:
        return size
    return 0


def _drop_local_paths(payload: Dict[str, Any]) -> None:
    """Remove ``local_path`` from every attachment of a payload off the wire.

    ``local_path`` only ever means "a file on this machine" and is set locally
    when a transfer lands on disk.  Accepted from a peer it would point our
    client at any file that peer cares to name.
    """
    att = payload.get("attachment")
    if isinstance(att, dict):
        att.pop("local_path", None)
    history = payload.get("history")
    if isinstance(history, list):
        for entry in history:
            if isinstance(entry, dict) and isinstance(entry.get("attachment"), dict):
                entry["attachment"].pop("local_path", None)


def _transport_pins_path(account: Account) -> Path:
    """Where this account's transport pins live, beside its chats."""
    from finet.storage.db import account_storage_dir

    return account_storage_dir(account) / "transport_pins.json"


class _UDPProtocol(asyncio.DatagramProtocol):
    def __init__(self, node: "FinetNode"):
        self.node = node

    def connection_made(self, transport) -> None:
        self.node._udp_transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        try:
            pkt = json.loads(data.decode("utf-8"))
        except Exception:
            return
        if self.node._loop:
            self.node._spawn_bg(self.node._dispatch_udp(addr, pkt))


class PeerConnection:
    @property
    def nid(self) -> str:
        """The peer's Fi.nID as proved by the signed hello ("" if unsigned).

        The connection id (peer_id) identifies one *link*, while the nID
        identifies the person: the same person may be reachable over a direct
        link and a relayed one, and only the nID can collapse those two into
        one node on the panel.
        """
        profile = getattr(self, "profile", None)
        try:
            return str((profile or {}).get("nid") or "")
        except AttributeError:  # a profile replaced by something odd
            return ""

    def __init__(self, peer_id: str, reader, writer, profile: Optional[Dict] = None):
        self.peer_id = peer_id
        self.reader = reader
        self.writer = writer
        self.profile = profile or {}
        self.device_id = str(self.profile.get("device_id") or "")
        self.alive = True
        self.outbound = False
        self.listen_port = 0
        #: Whether Windows Firewall lets other devices reach our TCP port.
        self.inbound_allowed = True
        #: Whether the peer says it can accept inbound connections, i.e. whether
        #: it is a relay candidate rather than a client that needs one.
        self.reachable = False
        #: The relay this peer uses, when it is behind hard NAT.
        self.relay_nid = ""
        self._send_lock = asyncio.Lock()
        # ── transport encryption ────────────────────────────────────────────
        # Session keys derived from the X25519 exchange in the handshake.  Both
        # empty means the peer did not offer encryption and the link stays
        # plaintext, which is reported rather than silently assumed.
        self.enc_send_key = b""
        self.enc_recv_key = b""
        # The session key is derived from two static X25519 keys, so it is the
        # same for every connection to this peer.  A counter that started at 0
        # would therefore reuse the same (key, nonce) pair after every
        # reconnect — the one way a ChaCha20-Poly1305 stream can be recovered.
        # A random 62-bit start gives each connection its own nonce range while
        # staying strictly increasing inside it, which is what the receiver
        # checks.  ``secrets``, not ``random``: a guessable start would let an
        # attacker aim for an overlap.
        self.enc_send_seq = secrets.randbits(62)
        self.enc_recv_seq = 0
        #: The encryption suite the peer advertised in its hello ("" = the
        #: older AES-GCM envelope).  The hello field is unsigned, so this is a
        #: capability, not a trust anchor: both answers decrypt fine.
        self.enc_peer_suite = ""

    @property
    def encrypted(self) -> bool:
        return bool(self.enc_send_key and self.enc_recv_key)

    #: Seconds a write may take beyond what a slow link needs for its size.
    WRITE_TIMEOUT = 10.0
    #: Throughput assumed for that allowance: a poor mobile uplink.  A flat
    #: 10 s budget closed the connection whenever a 2 MB packet met a link
    #: slower than ~1.6 Mbit/s, i.e. a large send kicked its sender out.
    WRITE_MIN_RATE = 64 * 1024

    async def send(self, packet: Dict[str, Any]) -> bool:
        if not self.alive:
            return False
        async with self._send_lock:
            if not self.alive:
                return False
            try:
                data = self._frame(packet)
            except (TypeError, ValueError) as exc:
                # Includes PacketTooLarge: the packet is unusable, the link is
                # fine.  Closing here used to drop every member of a room the
                # moment one oversized message was relayed to them.
                logger.warning("Not sending a packet to %s: %s", self.peer_id, exc)
                return False
            except Exception:
                # A failed seal on an encrypted link must not fall back to
                # plaintext — the peer would treat it as a downgrade.
                logger.warning("Transport seal failed for %s", self.peer_id, exc_info=True)
                self.close()
                return False
            try:
                self.writer.write(data)
                await asyncio.wait_for(
                    self.writer.drain(),
                    timeout=self.WRITE_TIMEOUT + len(data) / self.WRITE_MIN_RATE,
                )
                return True
            except Exception:
                self.close()
                return False

    def _frame(self, packet: Dict[str, Any]) -> bytes:
        """Serialise (and seal) one packet.  Runs under the send lock.

        The sequence bump and the write share the lock: frames must reach the
        wire in sequence order, or the receiver's strict-increase replay check
        drops them silently.
        """
        if not self.enc_send_key:
            return encode_packet(packet)
        plain = json.dumps(packet, ensure_ascii=False).encode("utf-8")
        if len(plain) * 4 // 3 > MAX_PACKET_BYTES:
            raise PacketTooLarge(f"packet of {len(plain)} bytes exceeds MAX_PACKET_BYTES")
        self.enc_send_seq += 1
        body = tcrypto.seal(
            self.enc_send_key, plain, self.enc_send_seq,
            modern=bool(self.enc_peer_suite),
        )
        if not body:
            raise RuntimeError("transport seal failed")
        return encode_packet({tcrypto.ENVELOPE_KEY: body})

    def decrypt_packet(self, packet: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Unwrap an encrypted envelope, or return the packet unchanged."""
        if not self.enc_recv_key:
            return packet
        blob = packet.get(tcrypto.ENVELOPE_KEY)
        if not isinstance(blob, str):
            # An unencrypted frame on a negotiated-encrypted link is a
            # downgrade attempt, not a peer that forgot.
            logger.warning("Dropping unencrypted packet from %s on an encrypted link", self.peer_id)
            return None
        plain = tcrypto.open_envelope(self.enc_recv_key, blob)
        if plain is None:
            logger.warning("Dropping undecryptable packet from %s", self.peer_id)
            return None
        # Replay protection.  The sender's sequence number rides in the nonce;
        # TCP delivers in order, so anything not strictly newer is either a
        # duplicate or a captured frame being replayed — both are refused.
        seq = tcrypto.envelope_seq(blob)
        if seq is None:
            return None
        if seq <= self.enc_recv_seq:
            logger.warning("Dropping replayed/stale frame from %s (seq %d <= %d)", self.peer_id, seq, self.enc_recv_seq)
            return None
        self.enc_recv_seq = seq
        try:
            decoded = json.loads(plain.decode("utf-8"))
        except Exception:
            return None
        return decoded if isinstance(decoded, dict) else None

    def close(self) -> None:
        self.alive = False
        try:
            self.writer.close()
        except Exception:
            pass


class FinetNode:
    """
    Decentralized host.
    Uses the native asyncio TCP mesh; libp2p is no longer part of the runtime.
    Protocols are namespaced /finet/* as in the plan.
    """

    #: Seconds between bootstrap re-probes.
    BOOTSTRAP_INTERVAL = 15.0

    #: How long a forced public-server refresh lets the hello round and the
    #: bootstrap probe settle before reading the list back.  Short enough that the
    #: button feels immediate, long enough that a fresh handshake has landed.
    PUBLIC_SERVERS_REFRESH_WAIT = 0.8

    #: Seconds a cached UDP-endpoint set stays fresh (see ``_udp_known``).
    UDP_ENDPOINTS_TTL = 5.0

    #: Seconds a cached bootstrap presence record is believed.  Members
    #: republish it on every heartbeat, so this is only a leak guard for nodes
    #: that left the group.
    BOOTSTRAP_USERS_TTL = 300.0

    def __init__(
        self,
        account: Account,
        port: int = DEFAULT_TCP_PORT,
        bootstrap: Optional[List[str]] = None,
        identity_secret: bytes | None = None,
    ):
        self.account = account
        self.port = port
        self.bootstrap = list(bootstrap or account.bootstrap_peers or BOOTSTRAP_PEERS)
        self.peer_id = account.peer_pub[:32] or account.nid[:32]
        # Ephemeral X25519 keypair for opportunistic transport encryption.  It
        # is regenerated per process, so a captured session key cannot be
        # replayed against a later session.
        self._enc_private, self._enc_public = tcrypto.generate_keypair()
        # Deterministic Ed25519 identity for signing the hello handshake.  Only
        # available once the account's identity secret has been unlocked; a
        # dedicated server node without a password keeps speaking unsigned.
        secret = identity_secret or b""
        if not secret:
            # A dedicated server (and a bare account) keeps its identity key
            # unencrypted: 32 bytes of hex.  An encrypted account blob is longer,
            # so this never mistakes one for the other.
            raw_key = str(getattr(account, "peer_priv_enc", "") or "")
            if len(raw_key) == 64:
                try:
                    secret = bytes.fromhex(raw_key)
                except ValueError:
                    secret = b""
        self._sign_private, self._sign_public = tcrypto.signing_keypair(secret)
        if self._sign_private is None:
            logger.warning(
                "No identity key: this node cannot sign its hello, and every "
                "other node will refuse the connection"
            )
        #: peer_id -> Ed25519 public key observed on the first signed hello.
        self._peer_sign_keys: Dict[str, str] = {}
        #: Peers that have completed an encrypted handshake at least once.  A
        #: later connection from them without encryption is a downgrade.
        self._enc_peers: Set[str] = set()
        #: (host, port) -> datagram session: directional AES-GCM keys, the two
        #: sequence counters and the peer's identity.  Keyed by endpoint because
        #: that is what a datagram arrives from; the hole punch fills it in.
        self._udp_sessions: Dict[Tuple[str, int], Dict[str, Any]] = {}
        #: nID -> Ed25519 public key, pinned on the first signed hello, punch or
        #: gossip entry.  Pins are shared across all three, so a key that is
        #: swapped on one path is refused on the others too.
        self._nid_sign_pins: Dict[str, str] = {}
        # Pins and the "this peer speaks encrypted" set are written to disk:
        # kept only in memory they were forgotten on every restart, so a peer
        # could be re-pinned (or re-admitted in plaintext) simply by waiting
        # for the user to relaunch the app.
        self._pins_path = _transport_pins_path(account)
        self._pins_dirty = False
        self._pins_saved_at = 0.0
        self._load_transport_pins()
        #: server_id -> room key.  Content in a room is sealed with it before
        #: it leaves this node; the key itself never goes to the DHT.
        self.server_room_keys: Dict[str, str] = {}
        # How this node reaches the rest of the world.  The global DHT mesh is
        # the default because it needs no setup from anybody; the other two are
        # opt-in alternatives that narrow the search scope.
        mode = str(getattr(account, "transport_mode", "") or DEFAULT_TRANSPORT_MODE).lower()
        self.transport_mode = mode if mode in TRANSPORT_MODES else DEFAULT_TRANSPORT_MODE
        self.dht_network = str(getattr(account, "dht_network", "") or DEFAULT_DHT_NETWORK)
        self.dht_routers = list(getattr(account, "dht_routers", []) or [])
        #: Extra DHT routers used in every DHT-ish mode, merged with the
        #: selected network instead of replacing it.
        self.dht_servers = list(getattr(account, "dht_servers", []) or [])
        #: Discover through every configured network at once.  The mode stays
        #: the user's "primary" one; this flag widens the scope.
        self.multi_network = bool(getattr(account, "multi_network", False))
        #: Extra networks added on top of the selected method.  ``None`` keeps
        #: the legacy union for accounts saved before the quick setup existed.
        active = getattr(account, "active_networks", None)
        self.active_networks = None if active is None else self._clean_networks(active)
        self.nat_enabled = bool(getattr(account, "nat_enabled", True))
        #: Per-address bootstrap dial state, for the Settings status readout.
        self.bootstrap_status: Dict[str, Dict[str, Any]] = {}
        #: Nodes discovered under the current bootstrap fingerprint (nid -> rec).
        self.bootstrap_users: Dict[str, Dict[str, Any]] = {}
        #: Why the last dial to a given endpoint failed.  ``_dial_once`` treats
        #: every failure as "no peer here", which is right for the mesh but
        #: useless in the Settings dialog: the user needs to tell "the host is
        #: down" from "our firewall swallowed the SYN".
        self._dial_error: Dict[tuple[str, int], str] = {}
        #: The bootstrap probe loop is runtime-managed: switching into bootstrap
        #: mode after start() must still dial the configured addresses.
        self._bootstrap_task: Optional[Any] = None
        self._bootstrap_wake = asyncio.Event()
        self.nat_mapping: Optional[Any] = None
        self.nat_status: Dict[str, Any] = {"state": "disabled" if not self.nat_enabled else "pending"}
        # ── relay role ───────────────────────────────────────────────────────
        # Whether this node can accept inbound connections is not a setting, it
        # is a property of the network it sits on.  ``role`` is recomputed once
        # the port mapping and the public address are known, and again whenever
        # a peer actually manages to dial us (the only real proof).
        self.relay_enabled = bool(getattr(account, "relay_enabled", True))
        self.role = ROLE_UNKNOWN
        self.inbound_confirmed = False
        #: Relay service, active only when we are a directly reachable node.
        self.relay_service = RelayService(self)
        #: The relay we use when we are behind hard NAT, and our link to it.
        self.relay_nid = ""
        self.relay_peer_id = ""
        self._relay_conn: Optional["PeerConnection"] = None
        self._relay_attempts: Dict[str, float] = {}
        self._relay_failures = 0
        #: Peers we only reach through a relay, keyed by their nid.
        self._relay_peers: Dict[str, RelayPeer] = {}
        #: (host, port) of relays the DHT advertised under the relay infohash.
        #: This is the only relay list a node with no working connection can
        #: obtain, because a gossiped record needs a peer to arrive over.
        self._relay_hints: List[Tuple[str, int]] = []
        self._relay_hints_lock = threading.Lock()
        #: When each relay hint was last dialled, so a dead one is not retried
        #: on every heartbeat.
        self._relay_hint_attempts: Dict[Tuple[str, int], float] = {}
        # ── guaranteed connectivity (DHT punch) ──────────────────────────────
        #: (host, port) -> monotonic time of the last DHT sighting.  The punch
        #: and connectivity loops keep working on these until a link exists.
        self._recent_dht_peers: Dict[Tuple[str, int], float] = {}
        #: network id -> (host, port) -> monotonic time the overlay rendezvous
        #: returned it.  A member found this way is shown online as soon as the
        #: link is up, before their gossiped membership record reaches us.
        self._net_seen: Dict[str, Dict[Tuple[str, int], float]] = {}
        #: (host, port) -> monotonic time of the last confirmed UDP hole.  A
        #: punched endpoint is a known UDP peer: its datagrams are relayed and
        #: its gossip/t2t is accepted like a connected peer's.
        self._udp_punched: Dict[Tuple[str, int], float] = {}
        #: UDP endpoints taken from the records we gossip, rebuilt on a timer by
        #: ``_udp_known``.  Deriving it per datagram re-exported the whole
        #: record table for every packet we relay, so normal traffic became
        #: quadratic in the size of that table.
        self._udp_endpoints: Set[Tuple[str, int]] = set()
        self._udp_endpoints_ts = 0.0
        #: (host, port) -> {ack_seen, last_knock, last_tcp_retry, tcp_retries}.
        self._punch_state: Dict[Tuple[str, int], Dict[str, float]] = {}
        #: (host, port) -> monotonic time of our last punch reply.  One knock
        #: must not become a flood of replies.
        self._punch_reply: Dict[Tuple[str, int], float] = {}
        #: (host, port) -> last key-negotiation knock, so an endpoint we cannot
        #: yet seal to is not re-knocked on every packet.
        self._udp_knock: Dict[Tuple[str, int], float] = {}
        self.dht = DHTStore(signer=self._dht_sign, verifier=self._dht_verify)
        self.gossip = GossipHub(
            signer=lambda env: sign_envelope(
                self._sign_private, self._sign_public, env, sender_nid=self.account.nid
            )
        )
        self.peers: Dict[str, PeerConnection] = {}
        #: Sockets currently in the handshake stage, counted per address.  A peer
        #: that never finishes its hello still occupies a slot, so this is what
        #: stops one host from holding them all; see ``MAX_HANDSHAKES_PER_IP``.
        self._handshake_by_ip: Dict[str, int] = {}
        #: ``peer_id:nonce`` of recently accepted signed hellos (replay guard).
        self._hello_nonces: Dict[str, float] = {}
        self._server: Optional[asyncio.AbstractServer] = None
        self._udp_transport = None
        self._lan: Optional[LANDiscovery] = None
        self._running = False
        self.inbound_allowed = True
        self._tasks: List[asyncio.Task] = []
        self._conn_tasks: List[asyncio.Task] = []
        self._bg_tasks: Set[asyncio.Task] = set()
        self._seen_packet_ids: Deque[str] = deque(maxlen=10000)
        self._seen_packet_set: Set[str] = set()
        self._recent_gossip: Deque[Dict[str, Any]] = deque(maxlen=300)
        #: Running byte total of ``_recent_gossip``; see GOSSIP_CACHE_MAX_BYTES.
        self._recent_gossip_bytes = 0
        # In-flight outbound dials, keyed by (host, port).  ``dial`` de-duplicates
        # concurrent attempts through this map, so it must exist before the first
        # dial or every outbound connection fails with AttributeError.
        self._dialing: Dict[tuple[str, int], asyncio.Task] = {}
        # Callbacks set by NetworkThread / services
        self.on_packet: Optional[Callable[[str, Dict], None]] = None
        self.on_peer: Optional[Callable[[Dict], None]] = None
        self.on_peer_lost: Optional[Callable[[str], None]] = None
        self.on_status: Optional[Callable[[str], None]] = None
        self.on_self_revoked: Optional[Callable[[str], None]] = None
        # Hosted servers state
        self.hosted_servers: Dict[str, Dict[str, Any]] = {}
        self.server_members: Dict[str, Set[str]] = {}  # server_id -> peer_ids
        self.server_member_profiles: Dict[str, Dict[str, Dict[str, Any]]] = {}
        # In-progress chunked attachment transfers, keyed by (server_id, file_id).
        # The host reassembles these and re-broadcasts one `msg` per file so the
        # clients never see the chunks.
        self._chunk_buffers: Dict[tuple, Dict[str, Any]] = {}
        # Per-source UDP token buckets (host -> {tokens, last}).  UDP has no
        # connection to close, so throttling the source is the only sanction.
        self._udp_rate: Dict[str, Dict[str, float]] = {}
        #: server_id -> the peer_id we joined as host.  Needed to authenticate
        #: relayed file chunks: without it any mesh peer could make us write
        #: files, so the host's identity has to be recorded at join time.
        self.server_hosts: Dict[str, str] = {}
        #: In-flight *received* chunk relays (host -> us), keyed like
        #: ``_chunk_buffers``.  These stream to a temp file, so they are kept
        #: separately from the host's in-memory reassembly buffers.
        self._relay_buffers: Dict[tuple, Dict[str, Any]] = {}
        #: Fields this node has joined.  The room key is kept here (memory only,
        #: never published for a password field) so the node can seal room
        #: content the same way it seals a Fi.Server room.
        self.joined_fields: Dict[str, Dict[str, Any]] = {}
        #: Last role the election gave us, per joined field, so the thread only
        #: reports a change when there is one.
        self._field_roles: Dict[str, Dict[str, Any]] = {}
        #: Highest membership count ever seen per field, so the public listing
        #: does not shrink just because gossip delivered members in two waves.
        self._field_totals: Dict[str, int] = {}
        # Screen sharing relay.  Lives here rather than in a window because the
        # host has to keep serving a share to somebody who joins later, and
        # nobody keeps a dialog open just to make that possible.
        self._screen_relay = ScreenRelayHost(self)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._libp2p = None
        self._rendezvous = None  # Mainline DHT worldwide peer discovery
        #: monotonic time of the last failed worldwide lookup per nid.
        self._nid_resolve_misses: Dict[str, float] = {}
        # Fi.Connections overlay networks (net_id -> {name, owner_nid, created, members})
        self.networks: Dict[str, Dict[str, Any]] = {}
        self.active_network_id: Optional[str] = None
        self.stun_mapping: Dict[str, Any] = {}
        # ── "Your Server" ────────────────────────────────────────────────────
        #: ``host:port`` of the user's own Fi.Net server (TRANSPORT_SERVER).
        self.own_server = str(getattr(account, "own_server", "") or "").strip()
        #: True when this node *is* such a server (``server.py``): it is
        #: reachable by definition, relays for everyone and answers
        #: ``server_info``.  Set by the server runner, never by a client.
        self.dedicated = False
        self.server_name = ""
        self.started_at = time.time()
        self.own_server_state: Dict[str, Any] = {"state": "idle", "error": "", "info": {}}
        self._own_server_conn: Optional["PeerConnection"] = None
        self._own_server_task: Optional[Any] = None
        self._own_server_wake = asyncio.Event()

    def profile(self, include_media: bool = False) -> Dict[str, Any]:
        return self.account.public_profile(include_media=include_media)

    def _packet_id(self, pkt: Dict[str, Any]) -> str:
        payload = pkt.get("payload") or {}
        if pkt.get("id"):
            return str(pkt.get("id"))
        if payload.get("id"):
            return f"payload:{payload.get('id')}"
        if payload.get("file_id"):
            return f"file:{payload.get('file_id')}:{payload.get('offset', 0)}"
        if payload.get("call_id"):
            return f"call:{pkt.get('action')}:{payload.get('call_id')}:{payload.get('candidate', '')}"
        return ""

    def _is_t2t_targeted_to_me(self, payload: Dict[str, Any]) -> bool:
        to_nid = payload.get("to_nid")
        to_linklocal = payload.get("to_linklocal")
        if not to_nid and not to_linklocal:
            return True
        return to_nid == self.account.nid or to_linklocal == self.account.linklocal

    def _remember_packet(self, packet_id: str) -> bool:
        """Return True for first time, False for duplicate packet ids."""
        if not packet_id:
            return True
        if packet_id in self._seen_packet_set:
            return False
        if len(self._seen_packet_ids) == self._seen_packet_ids.maxlen:
            old = self._seen_packet_ids[0]
            self._seen_packet_set.discard(old)
        self._seen_packet_ids.append(packet_id)
        self._seen_packet_set.add(packet_id)
        return True

    #: Largest gossip entry we will verify, ingest and re-relay.  A publisher
    #: signs its own presence announcement, and a relay forwards it to everybody
    #: it knows: without a cap one 64 MiB envelope is a 64 MiB × peers bill paid
    #: by every node in the mesh.
    GOSSIP_MAX_BYTES = 2 * 1024 * 1024
    #: Total bytes of recent entries handed to a newly connected peer.
    GOSSIP_CACHE_MAX_BYTES = 8 * 1024 * 1024
    #: Peers one accepted entry is re-relayed to.  Gossip converges; a node
    #: with 300 peers does not need 300 copies of the same announcement to send
    #: one onward.
    GOSSIP_FANOUT = 16

    @classmethod
    def _byte_size(cls, value: Any, limit: Optional[int] = None) -> int:
        """Approximate on-the-wire size of a decoded packet, in bytes.

        Walks the structure instead of serialising it and stops as soon as
        ``limit`` is passed — the point of the check is the entries that are far
        too big to be worth encoding.
        """
        stack = [value]
        used = 0
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                for key, sub in item.items():
                    used += len(str(key))
                    stack.append(sub)
            elif isinstance(item, (list, tuple, set)):
                stack.extend(item)
            elif isinstance(item, (str, bytes)):
                used += len(item)
            else:
                used += len(str(item))
            if limit is not None and used > limit:
                return used
        return used

    def _cache_gossip(self, envelope: Dict[str, Any]) -> None:
        inner = envelope.get("payload") or {}
        if isinstance(inner, dict) and inner.get("kind") in ("presence", "leave"):
            # Do not replay stale BayEvery presence beats to future peers.
            return
        size = self._byte_size(envelope)
        if size > self.GOSSIP_MAX_BYTES:
            # Normally rejected by ``_accept_gossip`` already; a locally
            # published entry has to be held to the same limit.
            logger.warning(
                "Not caching gossip entry %s: %d bytes is over the %d limit",
                str(envelope.get("msg_id") or "")[:40], size, self.GOSSIP_MAX_BYTES,
            )
            return
        msg_id = envelope.get("msg_id")
        if msg_id and any(env.get("msg_id") == msg_id for env in self._recent_gossip):
            return
        self._recent_gossip_bytes += size
        while (
            self._recent_gossip
            and self._recent_gossip_bytes > self.GOSSIP_CACHE_MAX_BYTES
        ):
            self._recent_gossip_bytes -= self._byte_size(self._recent_gossip.popleft())
        if len(self._recent_gossip) == self._recent_gossip.maxlen:
            # The deque is about to drop its oldest entry by itself; the byte
            # total has to follow it, or the budget creeps upward forever.
            self._recent_gossip_bytes -= self._byte_size(self._recent_gossip[0])
        self._recent_gossip.append(envelope)

    async def _send_recent_gossip(self, conn: PeerConnection) -> None:
        for env in list(self._recent_gossip):
            await conn.send({"action": "gossip", "protocol": "finet/gossip", "payload": env})

    async def _relay_gossip(
        self, envelope: Dict[str, Any], exclude: Optional[Set[str]] = None
    ) -> None:
        """Re-send one accepted entry, to a bounded and stable set of peers.

        Sorted by peer id rather than sampled at random: every relay picking a
        different handful is how an entry stops reaching half the mesh, and a
        fixed handful still converges because each of them relays further.
        """
        exclude = exclude or set()
        targets = sorted(
            (pid for pid, peer in self.peers.items()
             if pid not in exclude and getattr(peer, "alive", True)),
        )[: self.GOSSIP_FANOUT]
        if not targets:
            return
        packet = {"action": "gossip", "protocol": "finet/gossip", "payload": envelope}
        await self.broadcast(packet, exclude=set(
            pid for pid in self.peers if pid not in set(targets)
        ))

    @staticmethod
    def _clean_host(host: str) -> str:
        host = (host or "").strip()
        if host.startswith("[") and host.endswith("]"):
            return host[1:-1]
        return host

    @classmethod
    def _parse_net_addr(cls, addr: str, scheme: str) -> tuple[str, int]:
        raw = (addr or "").strip().replace(f"{scheme}://", "", 1)
        if raw.startswith("[") and "]:" in raw:
            host, port_s = raw[1:].rsplit("]:", 1)
            return host, int(port_s)
        host, port_s = raw.rsplit(":", 1)
        return cls._clean_host(host), int(port_s)

    @classmethod
    def _parse_tcp_addr(cls, addr: str) -> tuple[str, int]:
        raw = (addr or "").strip().replace("tcp://", "", 1)
        if raw.startswith("[") and "]:" in raw:
            host, port_s = raw[1:].rsplit("]:", 1)
            return host, int(port_s)
        host, port_s = raw.rsplit(":", 1)
        return cls._clean_host(host), int(port_s)

    @staticmethod
    def _local_ipv4() -> str:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                return s.getsockname()[0]
        except Exception:
            return "127.0.0.1"

    @staticmethod
    def _local_ipv6() -> str:
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET6):
                ip = str(info[4][0]).split("%", 1)[0]
                if ip and ip != "::1" and not ip.lower().startswith("fe80:"):
                    return ip
        except Exception:
            pass
        return ""

    def _advertised_udp_addresses(self) -> List[str]:
        if not self.stun_mapping.get("address") or not self.stun_mapping.get("port"):
            return []
        host = str(self.stun_mapping.get("address"))
        port = int(self.stun_mapping.get("port") or self.port)
        if ":" in host and not host.startswith("["):
            return [f"udp://[{host}]:{port}"]
        return [f"udp://{host}:{port}"]

    def announced_port(self) -> int:
        """The port the outside world must dial — not the one we listen on.

        A router is free to map the port we asked for to a different external
        one; NAT-PMP answers with the number it actually assigned, and UPnP
        implementations are known to ignore ``NewExternalPort``.  Advertising
        ``self.port`` in that case publishes an address that is not forwarded,
        so the LAN keeps working while every dial from the internet is refused
        or times out — which is exactly what "works at home, not across the
        internet" looks like from the user's side.
        """
        mapping = self.nat_mapping
        if mapping is not None and getattr(mapping, "ok", False):
            external = int(getattr(mapping, "external_port", 0) or 0)
            if 1 <= external <= 65535:
                return external
        return self.port

    def _advertised_addresses(self, public_ip: str = "") -> List[str]:
        addresses: List[str] = []

        def add(host: str, port: int) -> None:
            host = self._clean_host(host)
            if not host:
                return
            if ":" in host and not host.startswith("["):
                value = f"tcp://[{host}]:{port}"
            else:
                value = f"tcp://{host}:{port}"
            if value not in addresses:
                addresses.append(value)

        # The public entry carries the external port, because that is the only
        # one a router forwards.  The LAN entries keep the local port: on the
        # local network nobody translates anything.
        add(public_ip, self.announced_port())
        add(self._local_ipv6(), self.port)
        # Every usable IPv4, not just the default-route one: that route is
        # often a VPN tunnel, and its address is precisely the one other
        # devices on the real LAN cannot reach.  Advertising only it is how a
        # drop code ended up naming nothing but loopback for a phone on the
        # same Wi-Fi.  Physical cards lead the list; the fallback stays in it.
        for host in netif.advertised_ipv4(self._local_ipv4()):
            add(host, self.port)
        add("127.0.0.1", self.port)
        return addresses

    def _own_tcp_endpoints(self) -> List[Tuple[str, int]]:
        """This node's own advertised ``(host, port)`` pairs.

        The DHT returns the address we announced ourselves, so every discovery
        counter has to subtract it — otherwise a lone node reports two peers.
        """
        public_ip = str(self.stun_mapping.get("address") or "")
        endpoints: List[Tuple[str, int]] = []
        for addr in self._advertised_addresses(public_ip):
            try:
                host, port = self._parse_tcp_addr(addr)
            except Exception:
                continue
            if (host, port) not in endpoints:
                endpoints.append((host, port))
        return endpoints

    async def _start_udp_transport(self) -> None:
        if self._udp_transport:
            return
        loop = asyncio.get_running_loop()
        transport, _protocol = await loop.create_datagram_endpoint(
            lambda: _UDPProtocol(self), local_addr=("0.0.0.0", self.port), allow_broadcast=True
        )
        self._udp_transport = transport

    async def _discover_stun_mapping(self) -> Dict[str, Any]:
        try:
            servers = stun_servers_from_env(STUN_SERVERS)
            mapping = await asyncio.to_thread(discover_mapped_address, servers, 1.8, self.port)
            return mapping or {}
        except Exception as exc:
            logger.info("STUN discovery failed: %s", exc)
            return {}

    @staticmethod
    def _pick_free_port() -> int:
        """Reserve a concrete TCP port number before binding it."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("", 0))
            return int(probe.getsockname()[1])

    async def _bind_server(self) -> None:
        """Bind the TCP listener on one port shared by every address family.

        ``start_server(host=None, port=0)`` is a trap: it binds IPv6 and IPv4
        with two separate calls, and with port 0 the kernel hands each family
        its *own* ephemeral port.  The node then advertises one of them while
        only answering on the other, so every IPv4 dial to it is refused — which
        is exactly what happened to a node that fell back to an ephemeral port
        because its configured port was busy.  Choosing the number up front makes
        both families land on it.

        The loop is deliberately narrow: it only re-rolls the port when a bind
        fails or the families disagree, and it gives up loudly rather than
        leaving the node running while unreachable.
        """
        if not self.port:
            self.port = self._pick_free_port()
        last_error: Optional[BaseException] = None
        for _ in range(5):
            for host in (None, "0.0.0.0"):
                try:
                    server = await asyncio.start_server(
                        self._handle_client, host=host, port=self.port, limit=HELLO_MAX_BYTES
                    )
                except OSError as exc:
                    last_error = exc
                    continue
                ports = sorted({s.getsockname()[1] for s in (server.sockets or [])})
                if len(ports) > 1:
                    # Never advertise a port we do not actually answer on.
                    server.close()
                    try:
                        await server.wait_closed()
                    except Exception:
                        pass
                    last_error = OSError(f"address families bound different ports: {ports}")
                    break
                if ports:
                    self.port = ports[0]
                self._server = server
                self._open_inbound()
                return
            self.port = self._pick_free_port()
        raise OSError(f"could not bind a TCP listener: {last_error}")

    def _open_inbound(self) -> None:
        """Record the inbound state; creating the rules belongs to ``fw``.

        Windows blocks unsolicited inbound connections, so a node that never
        gets a firewall rule can dial out but nobody can dial it.  ``fw`` now
        owns that: it creates the listener rules once at startup and repairs
        them instead of adding copies, while calling ``netsh`` from here on
        every launch is what filled the registry with dozens of duplicates and
        stalled the event loop for a second.  Only a cached answer is read;
        the startup repair reports back through ``inbound_allowed``.
        """
        try:
            from finet.network import fw

            if fw.port_cached(self.port, "TCP"):
                self.inbound_allowed = True
        except Exception:  # noqa: BLE001 - a firewall refusal is not fatal
            logger.debug("node: firewall state unavailable", exc_info=True)

    def allow_inbound(self) -> bool:
        """Open the node's port for other devices (may raise one UAC prompt)."""
        try:
            from finet.network.webshare import allow_port_inbound

            self.inbound_allowed = bool(allow_port_inbound(self.port))
        except Exception:  # noqa: BLE001
            logger.debug("node: inbound allow failed", exc_info=True)
        return bool(self.inbound_allowed)

    async def start(self) -> None:
        self._running = True
        self._loop = asyncio.get_running_loop()
        self._set_status("connecting")
        
        # Bind first: LAN discovery advertises this port, and it must not wait
        # for STUN/HTTP lookups that can block for tens of seconds offline.
        await self._bind_server()
        self._start_lan_discovery()

        # Get public IP for global connectivity. STUN is preferred because it
        # tells peers the actual NAT-mapped UDP endpoint; HTTP IP is fallback.
        self.stun_mapping = await self._discover_stun_mapping()
        public_ip = str(self.stun_mapping.get("address") or "") or await self._get_public_ip()

        if not self.stun_mapping or int(self.stun_mapping.get("local_port", self.port) or self.port) != self.port:
            self.stun_mapping = await self._discover_stun_mapping()
            if self.stun_mapping.get("address"):
                public_ip = str(self.stun_mapping.get("address"))

        try:
            await self._start_udp_transport()
        except Exception as exc:
            logger.info("UDP transport unavailable: %s", exc)

        self.dht.put_nid(
            self.account.nid,
            {
                "peer_id": self.peer_id,
                "addrs": self._advertised_addresses(public_ip),
                "public_ip": public_ip,
                "stun": self.stun_mapping,
                "udp_addrs": self._advertised_udp_addresses(),
                "profile": self.profile(),
                "last_seen": time.time(),
            },
        )

        # Ask the local router to forward our port.  Without this a node behind
        # a home router can dial out but never be dialled, which silently
        # degrades the worldwide mesh into one-way links.
        await self._open_nat_mapping()

        # Decide whether we are a relay or a node that needs one.  This has to
        # happen before the rendezvous starts, because the role is part of what
        # we tell every peer in our hello.
        self.refresh_role()
        self.announce_relay_presence()

        # Worldwide serverless discovery: announce our reachable TCP port on the
        # public Mainline DHT and dial every other Fi.Net node found there. This
        # is what lets BayEvery (gossip) and t2t-by-Fi.nID work across the
        # internet without the user running any bootstrap server.
        self._start_rendezvous()

        # Subscribe BayEvery
        self.gossip.subscribe(MESH_TOPIC_BAYEVERY, self._on_bayevery_envelope)
        
        # Send initial presence to BayEvery.  The first beat carries the
        # pictures; the periodic repeats in _send_presence_loop drop them so a
        # 30-second UDP broadcast stays small.
        presence_env = self.gossip.make_envelope(
            MESH_TOPIC_BAYEVERY,
            self._bayevery_presence_payload(include_media=True),
            self.peer_id,
        )
        self._tasks.append(asyncio.create_task(self._send_presence_loop(presence_env)))

        self._libp2p = None

        self._tasks.append(asyncio.create_task(self._heartbeat_loop()))
        self._ensure_bootstrap_loop()
        self._ensure_own_server_loop()
        self._tasks.append(asyncio.create_task(self._reconnect_loop()))
        self._tasks.append(asyncio.create_task(self._mesh_expand_loop()))
        # Guaranteed-connectivity engine: UDP hole punching against every
        # DHT-discovered endpoint, and the isolated-node loop that forces
        # discovery sweeps and relay registration until a link exists.
        self._tasks.append(asyncio.create_task(self._punch_loop()))
        self._tasks.append(asyncio.create_task(self._connectivity_loop()))
        self._set_status("connected")
        logger.info(
            "Fi.Net node started on port %s peer=%s discovery=%s dht_network=%s nat=%s",
            self.port,
            self.peer_id,
            self.transport_mode,
            self.dht_network,
            self.nat_status.get("state"),
        )

    def _spawn_bg(self, coro) -> Optional[asyncio.Task]:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = self._loop
        if loop is None or loop.is_closed():
            close = getattr(coro, "close", None)
            if close is not None:
                close()
            return None
        task = loop.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def stop(self) -> None:
        self._running = False
        if self.peers and hasattr(self, "gossip"):
            try:
                leave_payload = {
                    "kind": "leave",
                    "sender_nid": self.account.nid,
                    "sender_snpid": self.account.snpid,
                    "msg_id": f"leave-{self.peer_id}-{uuid.uuid4().hex[:10]}",
                    "ts": time.time(),
                }
                env = self.gossip.make_envelope(MESH_TOPIC_BAYEVERY, leave_payload, self.peer_id)
                leave_pkt = {"action": "gossip", "protocol": "finet/gossip", "payload": env}
                await asyncio.wait_for(self.broadcast(leave_pkt), timeout=0.4)
            except Exception:
                pass
        for p in list(self.peers.values()):
            p.close()
        pending = self._tasks + self._conn_tasks + list(self._bg_tasks)
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()
        self._conn_tasks.clear()
        self._bg_tasks.clear()
        self.peers.clear()
        if self._udp_transport:
            try:
                self._udp_transport.close()
            except Exception:
                pass
            self._udp_transport = None
        if self._server:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)
            except Exception:
                pass
            self._server = None
        if self._lan:
            self._lan.stop()
            self._lan = None
        if self._rendezvous:
            try:
                self._rendezvous.stop()
            except Exception:
                pass
            self._rendezvous = None
        await self._close_nat_mapping()
        self._save_transport_pins(force=True)
        self._set_status("disconnected")

    def _track_read_loop(self, conn: PeerConnection) -> None:
        task = asyncio.create_task(self._read_loop(conn))
        self._conn_tasks.append(task)

        def _done(t: asyncio.Task) -> None:
            try:
                self._conn_tasks.remove(t)
            except ValueError:
                pass

        task.add_done_callback(_done)

    def _set_status(self, s: str) -> None:
        if self.on_status:
            try:
                self.on_status(s)
            except Exception:
                pass

    def _start_lan_discovery(self) -> None:
        """Announce/browse Fi.Net nodes on the local network.

        Called as early as possible in ``start()``: it only needs the TCP port,
        and waiting for STUN or the public-IP lookup would leave two nodes on
        the same LAN invisible to each other while offline.
        """
        try:
            if self._lan is not None:
                self._lan.stop()
            self._lan = LANDiscovery(
                linklocal=self.account.linklocal,
                nid=self.account.nid,
                display_name=self.account.name,
                port=self.port,
                on_peer=self._on_lan_peer,
                udp_port=lan_udp_port(),
            )
            self._lan.start()
        except Exception as e:
            logger.warning("LAN discovery init failed: %s", e)
            self._lan = None

    def _on_lan_peer(self, peer: Dict) -> None:
        if self.on_peer:
            try:
                self.on_peer(peer)
            except Exception:
                pass
        # Auto-dial LAN peers (UDP thread → asyncio loop)
        if self._loop and peer.get("host") and peer.get("port"):
            asyncio.run_coroutine_threadsafe(
                self.dial(peer["host"], int(peer["port"])), self._loop
            )

    def _on_rendezvous_peers(self, peers: List[Tuple[str, int]], infohash: bytes = b"") -> None:
        """Callback from the Mainline DHT thread: dial discovered Fi.Net nodes.

        Runs off the event loop, so marshal the dials back onto it. ``dial``
        already de-duplicates by host:port and rejects our own peer_id, and we
        additionally skip our own advertised endpoints and non-routable hosts.
        ``infohash`` tells us which key (global mesh / nid / server / a specific
        Fi.Connections network) the peers were found under; membership itself is
        exchanged through the gossiped DHT records once the dial succeeds.
        """
        loop = self._loop
        if not peers:
            return
        if infohash and infohash == relay_infohash():
            self._note_relay_hints(peers)
        if not loop or not self._running:
            return
        own: Set[Tuple[str, int]] = set(self._own_tcp_endpoints())
        targets: List[Tuple[str, int]] = []
        for host, port in peers:
            if not host or not port or host in ("0.0.0.0", "::", "127.0.0.1"):
                continue
            if (host, port) in own:
                continue
            targets.append((host, port))
        if not targets:
            return

        async def dial_batch() -> None:
            now = time.monotonic()
            for host, port in targets:
                self._recent_dht_peers[(host, port)] = now
            if infohash:
                for net_id in list(self.networks.keys()):
                    if network_infohash(net_id) == infohash:
                        seen = self._net_seen.setdefault(net_id, {})
                        for addr in targets:
                            seen[addr] = now
                        break
            # Concurrent, because a dial to a dead address costs the full 5 s
            # connect timeout.  Sequentially, a handful of stale DHT records
            # would keep every live peer waiting behind them for half a minute —
            # which is exactly what "nobody is reachable at startup" looks like.
            gate = asyncio.Semaphore(8)

            async def one(host: str, port: int) -> None:
                async with gate:
                    if not self._running:
                        return
                    try:
                        await self.dial(host, port)
                    except Exception:
                        pass

            await asyncio.gather(*(one(h, p) for h, p in targets[:24]))

        try:
            asyncio.run_coroutine_threadsafe(dial_batch(), loop)
        except Exception:
            pass

    # ── reachability ─────────────────────────────────────────────────────────
    async def _open_nat_mapping(self) -> None:
        """Ask the local router to forward our TCP port (UPnP, then NAT-PMP)."""
        if not self.nat_enabled:
            self.nat_status = {"state": "disabled"}
            return
        try:
            from finet.network import nat as nat_mod

            mapping = await asyncio.to_thread(
                nat_mod.open_port, self.port, "TCP", NAT_MAPPING_LIFETIME
            )
            self.nat_mapping = mapping
            self.nat_status = {
                "state": "mapped" if mapping.ok else "unavailable",
                "method": mapping.method,
                "external_ip": mapping.external_ip,
                "external_port": mapping.external_port,
                "error": mapping.error,
            }
            if mapping.ok:
                logger.info("Router accepted a port mapping: %s", mapping.summary())
            else:
                logger.info("No automatic port mapping: %s", mapping.error)
        except Exception as exc:  # noqa: BLE001 - never block startup
            logger.info("Port mapping attempt failed: %s", exc)
            self.nat_status = {"state": "unavailable", "error": str(exc)}

    async def _close_nat_mapping(self) -> None:
        if not self.nat_mapping:
            return
        try:
            from finet.network import nat as nat_mod

            await asyncio.to_thread(nat_mod.close_port, self.port, "TCP", self.nat_mapping)
        except Exception:
            pass
        self.nat_mapping = None

    # ── relay role ───────────────────────────────────────────────────────────
    def is_reachable(self) -> bool:
        """Can other nodes open a connection to us?"""
        return self.role == ROLE_DIRECT

    def refresh_role(self) -> str:
        """Recompute whether we are a relay or a client that needs one.

        Called once the port mapping and public address are known, and again
        every time something changes the answer — most importantly an inbound
        connection, which is the only evidence that is not an inference.
        """
        public_ip = str(self.stun_mapping.get("address") or "")
        local_ip = self._local_ipv4()
        if self.dedicated:
            # A server the user runs for others is reachable by definition —
            # that is the whole point of running it — whatever NAT inference
            # says about a cloud machine's 1:1-mapped address.
            role = ROLE_DIRECT
        else:
            role = classify_role(
                nat_state=str(self.nat_status.get("state") or ""),
                public_ip=public_ip,
                local_ip=local_ip,
                inbound_confirmed=self.inbound_confirmed,
            )
        if role != self.role:
            logger.info(
                "Reachability role: %s (nat=%s public=%s local=%s confirmed=%s)",
                role, self.nat_status.get("state"), public_ip or "-", local_ip or "-",
                self.inbound_confirmed,
            )
            self.role = role
        # ``relay_enabled`` never changes the role itself: a reachable node
        # stays reachable either way.  It only decides whether we advertise
        # ourselves as somebody else's relay (see announce_relay_presence).
        return self.role

    def note_inbound(self) -> None:
        """A peer dialled us successfully — we are provably reachable."""
        if not self.inbound_confirmed:
            self.inbound_confirmed = True
            self.refresh_role()
            self.announce_relay_presence()

    def announce_relay_presence(self) -> None:
        """Publish our role so others can find a relay, or find us through one."""
        nid = self.account.nid
        public_ip = str(self.stun_mapping.get("address") or "")
        # Our role decides whether the DHT should be told we are dialable, so
        # the rendezvous registration is kept in step here rather than only at
        # startup — the role can change the moment somebody dials us.
        self._sync_relay_announce()
        # A client of a user-run server relays through that server only; it
        # must not advertise itself as a relay for the others on it.
        offers_relay = self.transport_mode != TRANSPORT_SERVER or self.dedicated
        if self.is_reachable() and self.relay_enabled and offers_relay:
            self.dht.put(
                relay_key(nid),
                {
                    "nid": nid,
                    "peer_id": self.peer_id,
                    "addrs": self._advertised_addresses(public_ip),
                    "capacity": self.relay_service.capacity,
                    "load": self.relay_service.load,
                    "ts": time.time(),
                },
            )
            return
        server_client = self.transport_mode == TRANSPORT_SERVER and not self.dedicated
        if self.relay_nid and (self.role == ROLE_RELAYED or server_client):
            self.dht.put(
                relay_path_key(nid),
                {
                    "nid": nid,
                    "peer_id": self.peer_id,
                    "relay": self.relay_nid,
                    "ts": time.time(),
                },
            )

    def relay_candidates(self) -> List[Dict[str, Any]]:
        """Relays we could ask to carry our traffic."""
        return relay_candidates(self.dht, exclude_nid=self.account.nid)

    def _sync_relay_announce(self, rendezvous: Optional[Any] = None) -> None:
        """Keep our relay-infohash registration in step with our role.

        Cheap and idempotent, so it can be called whenever the role changes:
        the rendezvous only re-arms the lookup for a key it has not seen.

        ``rendezvous`` is passed explicitly while the node is starting, because
        ``self._rendezvous`` is only assigned after the registrations — reading
        it here would silently do nothing, which is exactly the bug that left
        relay discovery off for the first heartbeat after every start.

        Scoped to the global DHT on purpose: in Fi.Connections mode the node is
        deliberately kept out of the public mesh, and this key lives in it.
        """
        rendezvous = rendezvous if rendezvous is not None else self._rendezvous
        if rendezvous is None or not self._uses_global_mesh():
            return
        if self.is_reachable() and self.relay_enabled:
            rendezvous.register(relay_infohash(), self.announced_port())
        else:
            rendezvous.register(relay_infohash(), 0)

    def _note_relay_hints(self, peers: List[Tuple[str, int]]) -> None:
        """Remember where relays were advertised, for when we need one.

        These come straight from the DHT peer list rather than from gossiped
        records, so they are the only relay addresses a node with no working
        connection can obtain.
        """
        public_ip = str(self.stun_mapping.get("address") or "")
        own_port = self.announced_port()
        with self._relay_hints_lock:
            for host, port in peers:
                if not host or not port or host in ("0.0.0.0", "::", "127.0.0.1"):
                    continue
                if host == public_ip and int(port) == own_port:
                    continue
                key = (host, int(port))
                if key not in self._relay_hints:
                    self._relay_hints.append(key)
            del self._relay_hints[8:]

    async def _dial_relay_hints(self) -> bool:
        """Dial the relays the DHT advertised, most promising first.

        Concurrent and bounded.  Sequentially, three stale hints would cost the
        full connect timeout each inside the heartbeat — which is where the
        "everything feels frozen" came from — and a hint that just failed is
        not retried for a while, so one dead relay cannot stall every round.
        """
        if self.is_reachable():
            return False
        now = time.time()
        with self._relay_hints_lock:
            hints = list(self._relay_hints)
        fresh = [
            (host, port)
            for host, port in hints
            if now - self._relay_hint_attempts.get((host, port), 0.0) >= 60.0
        ][:3]
        if not fresh:
            return False
        for key in fresh:
            self._relay_hint_attempts[key] = now
        gate = asyncio.Semaphore(3)

        async def one(host: str, port: int) -> Optional[PeerConnection]:
            async with gate:
                try:
                    return await self.dial(host, port)
                except Exception:
                    return None

        for conn in await asyncio.gather(*(one(h, p) for h, p in fresh)):
            if conn is not None and await self._register_with_relay(conn):
                return True
        return False

    def _relay_candidate_conns(self) -> List[PeerConnection]:
        """Connected peers that said they can accept inbound connections."""
        return [p for p in list(self.peers.values()) if getattr(p, "reachable", False)]

    async def ensure_relay(self) -> bool:
        """Make sure we have a relay, picking one if we do not.

        Candidates are tried in order of how cheap they are to reach: a peer we
        are already connected to first (no new socket, and we already know it is
        alive), then relays advertised in the DHT.  A client of a user-run
        server uses that server and nothing else; its own loop keeps it so.
        """
        if self.transport_mode == TRANSPORT_SERVER and not self.dedicated:
            return bool(self._relay_conn is not None and self._relay_conn.alive)
        if self.is_reachable():
            return False
        if self._relay_conn is not None and self._relay_conn.alive:
            return True
        self._relay_conn = None
        self.relay_nid = ""

        tried = 0
        for peer in self._relay_candidate_conns():
            if tried >= 3:
                break
            tried += 1
            if await self._register_with_relay(peer):
                return True

        # Relays the DHT itself pointed us at.  Tried before the gossiped
        # records because those records can only have arrived from a peer we
        # are already talking to — which is exactly what we do not have.
        if await self._dial_relay_hints():
            return True

        for candidate in self.relay_candidates():
            if tried >= 5:
                break
            nid = candidate["nid"]
            if time.time() - self._relay_attempts.get(nid, 0.0) < 60.0:
                continue
            self._relay_attempts[nid] = time.time()
            tried += 1
            conn = await self._dial_relay(nid)
            if conn is not None and await self._register_with_relay(conn):
                return True
        if tried:
            self._relay_failures += 1
        return False

    async def _register_with_relay(self, conn: PeerConnection, timeout: float = 3.0) -> bool:
        """Ask ``conn`` to relay for us and wait for its answer.

        The reply arrives asynchronously on the read loop, so this waits for the
        relay to be adopted instead of racing it: a relay that accepts and then
        says nothing would otherwise look like a success.
        """
        if conn is None or not getattr(conn, "reachable", False) or conn.peer_id == self.peer_id:
            return False
        sent = await conn.send(
            {
                "action": "relay",
                "protocol": PROTOCOL_RELAY,
                "payload": {"sub": "register", "nid": self.account.nid, "peer_id": self.peer_id},
            }
        )
        if not sent:
            return False
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._relay_conn is conn and self.relay_nid:
                return True
            await asyncio.sleep(0.05)
        return False

    def _adopt_relay(self, conn: PeerConnection, relay_nid: str, relay_peer: str) -> None:
        self._relay_conn = conn
        self.relay_nid = relay_nid
        self.relay_peer_id = relay_peer
        self._relay_failures = 0
        logger.info("Using %s as our relay", relay_nid[:12])
        self.announce_relay_presence()

    async def deliver_direct(self, nid: str, packet: Dict[str, Any]) -> bool:
        """Deliver without falling back to a relay.

        The relay service calls this so that forwarding a packet can never
        recurse back into the relay path that produced it.
        """
        record = self.dht.get_nid(nid)
        if record and await self._deliver_via_record(record, packet):
            return True
        for peer in list(self.peers.values()):
            if isinstance(peer, RelayPeer):
                continue
            if (peer.profile or {}).get("nid") == nid:
                return await peer.send(packet)
        return False

    async def _dial_relay(self, nid: str) -> Optional[PeerConnection]:
        """Connect to a relay we are not already talking to."""
        record = self.dht.get(relay_key(nid)) or {}
        own = self._local_ipv4()
        for addr in record.get("addrs") or []:
            try:
                host, port = self._parse_tcp_addr(addr)
            except Exception:
                continue
            # A relay's record carries its whole address list, including
            # loopback; dialling that would connect to whatever is on *our*
            # machine at that port, not to the relay.
            if host in ("127.0.0.1", "::1", "0.0.0.0", "::"):
                continue
            if own and host == own and port == self.port:
                continue
            try:
                conn = await self.dial(host, port)
            except Exception:
                conn = None
            if conn is not None:
                return conn
        return None

    async def send_via_relay(
        self,
        to_nid: str,
        packet: Dict[str, Any],
        hops: int = 1,
        exclude: Optional[PeerConnection] = None,
    ) -> bool:
        """Forward ``packet`` to ``to_nid`` through whichever relay can reach it.

        Preference order: the relay ``to_nid`` itself advertises — so we do not
        bounce the packet off a relay that has never heard of them, and a pair of
        hard-NAT nodes each on their own relay still meet in the middle — then
        our own relay, then any connected peer willing to relay.  ``exclude``
        keeps a relay from handing a packet straight back where it came from,
        and ``hops`` bounds the chain.
        """
        if not to_nid or to_nid == self.account.nid or hops > MAX_RELAY_HOPS:
            return False
        payload = {
            "sub": "forward",
            "to": to_nid,
            "from": self.account.nid,
            "hops": hops,
            "packet": packet,
        }
        targets: List[PeerConnection] = []

        def push(conn: Optional[PeerConnection]) -> None:
            if (
                conn is not None
                and conn is not exclude
                and getattr(conn, "alive", False)
                and conn not in targets
            ):
                targets.append(conn)

        their_relay = relay_path_for(self.dht, to_nid)
        if their_relay:
            if their_relay == self.relay_nid:
                push(self._relay_conn)
            for peer in list(self.peers.values()):
                if (peer.profile or {}).get("nid") == their_relay:
                    push(peer)
            if not targets:
                push(await self._dial_relay(their_relay))
        push(self._relay_conn)
        for peer in self._relay_candidate_conns():
            if len(targets) >= 4:
                break
            push(peer)

        for conn in targets:
            if await conn.send({"action": "relay", "protocol": PROTOCOL_RELAY, "payload": payload}):
                return True
        return False

    def _relay_peer_for(
        self, nid: str, payload: Dict[str, Any], from_roster: bool = False
    ) -> RelayPeer:
        """Get or create the virtual peer standing in for a relayed node."""
        peer = self._relay_peers.get(nid)
        if peer is None or not peer.alive:
            peer = RelayPeer(
                nid,
                str(payload.get("from_peer") or ""),
                str(payload.get("relay_nid") or self.relay_nid),
                self.send_via_relay,
                payload.get("from_profile") or {},
            )
            peer.from_roster = from_roster
            self._relay_peers[nid] = peer
            # A real socket to the same node wins over the virtual stand-in:
            # roster and direct discovery race, and overwriting the live
            # connection would silently route all traffic back through the
            # relay and leave the socket unread.
            current = self.peers.get(peer.peer_id)
            if current is None or isinstance(current, RelayPeer) or not current.alive:
                self.peers[peer.peer_id] = peer
            if self.on_peer:
                self.on_peer(
                    {
                        "peer_id": peer.peer_id,
                        "nid": nid,
                        "linklocal": "",
                        "name": peer.profile.get("name", nid[:8]),
                        "host": "relay",
                        "port": 0,
                        "mode": "relay",
                        "profile": peer.profile,
                    }
                )
        elif payload.get("from_profile"):
            peer.profile.update(payload["from_profile"])
        if peer.alive and from_roster:
            peer.from_roster = True
        return peer

    def _drop_relay_peers(self, conn: PeerConnection) -> None:
        """Forget relayed peers whose relay link has gone away."""
        if self._relay_conn is not conn:
            return
        self._relay_conn = None
        self.relay_nid = ""
        self.relay_peer_id = ""
        for nid, peer in list(self._relay_peers.items()):
            peer.close()
            self._relay_peers.pop(nid, None)
            # A real socket may share this peer id — the roster and discovery
            # race — and it must survive the relay link going away.
            if self.peers.get(peer.peer_id) is peer:
                self.peers.pop(peer.peer_id, None)
            if self.on_peer_lost:
                self.on_peer_lost(peer.peer_id)

    def relay_status(self) -> Dict[str, Any]:
        """Everything the Settings dialog needs to describe our role."""
        service = self.relay_service.status()
        return {
            "role": self.role,
            "enabled": self.relay_enabled,
            "reachable": self.is_reachable(),
            "confirmed": self.inbound_confirmed,
            "relay_nid": self.relay_nid,
            "relay_peer_id": self.relay_peer_id,
            "relay_connected": bool(self._relay_conn and self._relay_conn.alive),
            "relayed_peers": len(self._relay_peers),
            "failures": self._relay_failures,
            **service,
        }

    # ── discovery scope ──────────────────────────────────────────────────────
    @staticmethod
    def _clean_networks(networks) -> List[str]:
        """Known extra networks, de-duplicated and in a stable order."""
        wanted = {str(token or "").strip().lower() for token in (networks or [])}
        return [
            token for token in (
                TRANSPORT_BOOTSTRAP, TRANSPORT_CONNECTIONS, TRANSPORT_SERVER,
            ) if token in wanted
        ]

    def _base_scopes(self) -> Set[str]:
        """The networks the selected method brings by itself."""
        if self.transport_mode == TRANSPORT_AUTO:
            return {TRANSPORT_DHT, TRANSPORT_AUTO}
        if self.transport_mode == TRANSPORT_CONNECTIONS:
            return {TRANSPORT_DHT, TRANSPORT_CONNECTIONS}
        return {self.transport_mode}

    def _active_scopes(self) -> Set[str]:
        """Which discovery methods are live right now.

        Normally exactly one, the selected mode.  With extra networks the node
        joins them on top of the method's own scope — which is what lets
        BayEvery and Fi.Servers say which network carried them instead of
        forcing one method for everything.  Accounts saved before the quick
        setup have no explicit list; they keep the old union so an upgrade
        does not silently drop a network they were using.
        """
        if not self.multi_network:
            return {self.transport_mode}
        if self.active_networks is None:
            scopes: Set[str] = {TRANSPORT_DHT, TRANSPORT_CONNECTIONS}
            if self.transport_mode == TRANSPORT_AUTO:
                # Automatic detection stays in charge of which DHT router goes
                # first; the other networks are simply added around it.
                scopes.add(TRANSPORT_AUTO)
            if self.bootstrap:
                scopes.add(TRANSPORT_BOOTSTRAP)
            if self.own_server:
                scopes.add(TRANSPORT_SERVER)
            return scopes
        return self._base_scopes() | set(self.active_networks)

    def _uses_global_mesh(self) -> bool:
        scopes = self._active_scopes()
        return bool(scopes & {TRANSPORT_DHT, TRANSPORT_AUTO})

    def network_tokens(self) -> List[str]:
        """Stable, language-neutral names of the live discovery methods."""
        tokens: List[str] = []
        if self.multi_network:
            scopes = self._active_scopes()
            for token in (
                TRANSPORT_DHT,
                TRANSPORT_BOOTSTRAP,
                TRANSPORT_CONNECTIONS,
                TRANSPORT_SERVER,
            ):
                if token in scopes:
                    tokens.append(token)
            return tokens or [self.transport_mode]
        return [self.transport_mode]

    def _start_rendezvous(self) -> None:
        """Start DHT rendezvous, scoped to the selected transport mode.

        ``dht``/``auto`` announce the global mesh and every Fi.nID,
        ``bootstrap`` announces only the fingerprint shared with the configured
        bootstrap so its users find each other, and ``connections`` announces
        only the Fi.Connections overlays.  With «several networks» the same
        registrations are made together.  In every mode the node also accepts
        inbound connections, so a reachable node is found regardless.
        """
        scopes = self._active_scopes()
        if not (scopes & {TRANSPORT_DHT, TRANSPORT_AUTO, TRANSPORT_CONNECTIONS, TRANSPORT_BOOTSTRAP}):
            self._rendezvous = None
            return
        try:
            rendezvous = MainlineRendezvous(
                on_peers=self._on_rendezvous_peers,
                own_endpoints=self._own_tcp_endpoints,
            )
            rendezvous.set_routers(self._dht_routers(), self.dht_network)
            auto = TRANSPORT_AUTO in scopes
            if hasattr(rendezvous, "set_auto"):
                rendezvous.set_auto(auto)
            # Announce the port a stranger has to dial, not the one we bound:
            # the Mainline DHT records exactly what we hand it, and a router
            # that renumbered our port would otherwise be announced with a
            # number nothing forwards.
            port = self.announced_port()
            if scopes & {TRANSPORT_DHT, TRANSPORT_AUTO}:
                # The dedicated Fi.Net frequency: announced and looked up here,
                # and nowhere else.  The other modes are deliberately scoped —
                # bootstrap shares only its fingerprint and connections only its
                # overlays — so they must not join the global mesh.
                rendezvous.register(mesh_infohash(), port)
                rendezvous.register(nid_infohash(self.account.nid), port)
            if TRANSPORT_BOOTSTRAP in scopes:
                fingerprint = self._bootstrap_fingerprint()
                if fingerprint:
                    rendezvous.register(bootstrap_infohash(fingerprint), port)
            if scopes & {TRANSPORT_DHT, TRANSPORT_AUTO, TRANSPORT_CONNECTIONS}:
                for net_id in list(self.networks.keys()):
                    rendezvous.register(network_infohash(net_id), port)
            # Relay discovery has to work without gossip, and this is why: a
            # node behind hard NAT has no peer to gossip with, so the relay
            # *records* (/finet/relay/<nid>) can never reach it.  Advertising
            # relays under their own infohash puts them in the DHT's peer list,
            # which anybody can look up without knowing anyone.  A node that
            # cannot be dialled registers the same key with port 0, so it sees
            # the relays without pretending to be one.
            #
            # Passed explicitly: ``self._rendezvous`` is not assigned until
            # below, so the no-argument form would return without registering.
            self._sync_relay_announce(rendezvous)
            rendezvous.start()
            self._rendezvous = rendezvous
            if auto:
                # Probing five routers takes seconds; doing it on the event
                # loop would freeze discovery (and the node's own packets)
                # while the UI says "connecting".
                threading.Thread(
                    target=self._auto_select_routers,
                    args=(rendezvous,),
                    name="finet-dht-auto",
                    daemon=True,
                ).start()
            logger.info(
                "DHT rendezvous started (mode=%s network=%s routers=%d auto=%s)",
                self.transport_mode,
                self.dht_network,
                len(self._dht_routers()),
                auto,
            )
        except Exception as exc:
            # "mainline doesn't work" used to be invisible: this was logged at
            # info and the node then silently ran without worldwide discovery.
            logger.warning("Mainline rendezvous unavailable: %s", exc)
            self._rendezvous = None

    def _dht_routers(self) -> List[str]:
        """Router list: selected network plus every extra DHT server.

        An empty list still means "the public Mainline routers"; the extras are
        additive, so Mainline stays available while a user also points Fi.Net
        at their own seeds.
        """
        routers: List[str] = list(self.dht_routers) if self.dht_network == DHT_NETWORK_CUSTOM else []
        for server in self.dht_servers:
            if server and server not in routers:
                routers.append(server)
        return routers

    def _auto_select_routers(self, rendezvous: Any) -> None:
        """Probe the configured seeds and keep the fastest one first."""
        try:
            best = rendezvous.select_best_router()
            logger.info("Automatic DHT router selection picked %s", best or "no answer")
        except Exception:
            logger.debug("automatic DHT router selection failed", exc_info=True)

    def select_best_dht(self) -> None:
        """Re-run automatic selection on demand (the Settings button)."""
        rendezvous = self._rendezvous
        if rendezvous is None or not hasattr(rendezvous, "select_best_router"):
            return
        threading.Thread(
            target=self._auto_select_routers,
            args=(rendezvous,),
            name="finet-dht-auto",
            daemon=True,
        ).start()

    def set_transport_mode(self, mode: str) -> str:
        """Switch discovery scope at runtime and restart the rendezvous."""
        mode = (mode or "").lower()
        if mode not in TRANSPORT_MODES:
            mode = DEFAULT_TRANSPORT_MODE
        if mode == self.transport_mode:
            return self.transport_mode
        self.transport_mode = mode
        self._restart_rendezvous()
        self._ensure_bootstrap_loop()
        self._ensure_own_server_loop()
        if TRANSPORT_BOOTSTRAP in self._active_scopes():
            self._bootstrap_wake.set()
        return self.transport_mode

    def set_relay_enabled(self, enabled: bool) -> bool:
        """Opt in or out of carrying other people's traffic.

        Turning it off does not make us unreachable — it only withdraws our
        relay advertisement, so nobody new picks us.  Existing registrations
        stay up: tearing them down would drop the sessions of the very people
        we are currently carrying, which is not what the switch says.
        """
        enabled = bool(enabled)
        if enabled == self.relay_enabled:
            return self.relay_enabled
        self.relay_enabled = enabled
        logger.info("Relay role %s", "enabled" if enabled else "disabled")
        # Re-publish (or stop publishing) our relay record so the DHT agrees
        # with the setting as soon as the next announce runs.
        self.announce_relay_presence()
        return self.relay_enabled

    def set_dht_network(self, network: str, routers: Optional[List[str]] = None) -> None:
        """Point the DHT client at a different network and re-resolve routers."""
        if network in (DHT_NETWORK_MAINLINE, DHT_NETWORK_CUSTOM):
            self.dht_network = network
        if routers is not None:
            self.dht_routers = [str(r).strip() for r in routers if str(r).strip()]
        if self._rendezvous:
            self._rendezvous.set_routers(self._dht_routers(), self.dht_network)

    def set_dht_servers(self, servers: Optional[List[str]]) -> None:
        """Replace the extra DHT servers merged into every DHT mode."""
        cleaned: List[str] = []
        for server in servers or []:
            value = str(server).strip()
            if value and value not in cleaned:
                cleaned.append(value)
        self.dht_servers = cleaned
        if self._rendezvous:
            self._rendezvous.set_routers(self._dht_routers(), self.dht_network)

    def set_active_networks(self, networks, multi: Optional[bool] = None) -> None:
        """Replace the extra networks joined on top of the selected method.

        ``multi`` is explicit because a method can keep a saved extra list while
        its scope is single again; when omitted the flag follows the list.
        """
        cleaned = None if networks is None else self._clean_networks(networks)
        enabled = bool(cleaned) if multi is None else bool(multi)
        if cleaned == self.active_networks and enabled == self.multi_network:
            return
        self.active_networks = cleaned
        self.multi_network = enabled
        self._restart_rendezvous()
        self._ensure_bootstrap_loop()
        self._ensure_own_server_loop()
        if TRANSPORT_BOOTSTRAP in self._active_scopes():
            self._bootstrap_wake.set()

    def _restart_rendezvous(self) -> None:
        if self._rendezvous:
            try:
                self._rendezvous.stop()
            except Exception:
                pass
            self._rendezvous = None
        if self._running:
            self._start_rendezvous()

    # ── bootstrap nodes ──────────────────────────────────────────────────────
    def _ensure_bootstrap_loop(self) -> None:
        """Keep the bootstrap probe loop running while mode is bootstrap.

        Idempotent, and safe to call from ``start()`` and from a live
        transport-mode switch: before this, the loop was only created at
        startup, so switching into bootstrap mode at runtime left the
        configured addresses permanently undialled.
        """
        if not self._running:
            return
        if TRANSPORT_BOOTSTRAP not in self._active_scopes():
            if self._bootstrap_task is not None and not self._bootstrap_task.done():
                self._bootstrap_task.cancel()
            self._bootstrap_task = None
            return
        if self._bootstrap_task is not None and not self._bootstrap_task.done():
            return
        self._bootstrap_task = asyncio.create_task(self._bootstrap_loop())
        self._tasks.append(self._bootstrap_task)

    def apply_bootstrap_peers(self, peers: List[str]) -> None:
        """Update the address list without restarting the rendezvous.

        Used before ``set_transport_mode``: the mode switch restarts the
        rendezvous anyway, and the fingerprint it announces is computed from
        this list, so the addresses must already be in place.
        """
        cleaned = [str(p).strip() for p in (peers or []) if str(p).strip()]
        if cleaned != list(self.bootstrap):
            self.bootstrap = cleaned
            self.bootstrap_status.clear()
            self.bootstrap_users.clear()

    def set_bootstrap(self, peers: List[str]) -> None:
        """Replace the bootstrap address list at runtime.

        The DHT group key is a fingerprint of the whole list, so changing the
        addresses means joining a different group: the rendezvous has to be
        restarted for the new fingerprint to be announced and looked up.
        """
        cleaned = [str(p).strip() for p in (peers or []) if str(p).strip()]
        old_fingerprint = self._bootstrap_fingerprint()
        self.bootstrap = cleaned
        self.bootstrap_status.clear()
        self.bootstrap_users.clear()
        if TRANSPORT_BOOTSTRAP not in self._active_scopes() or not self._running:
            return
        if self._bootstrap_fingerprint() != old_fingerprint and self._rendezvous is not None:
            self._restart_rendezvous()
        self._ensure_bootstrap_loop()
        self._bootstrap_wake.set()

    # ── "Your Server": a Fi.Net server the user runs themselves ─────────────
    #: Seconds between connection attempts while the server is unreachable,
    #: and between ``server_info`` refreshes once connected.
    OWN_SERVER_RETRY = 10.0
    OWN_SERVER_INFO_INTERVAL = 15.0

    def _ensure_own_server_loop(self) -> None:
        """Keep the server link loop running exactly while it is needed."""
        if not self._running:
            return
        wanted = TRANSPORT_SERVER in self._active_scopes() and not self.dedicated
        task = self._own_server_task
        if not wanted:
            if task is not None and not task.done():
                task.cancel()
            self._own_server_task = None
            self._drop_own_server_link()
            self.own_server_state = {"state": "idle", "error": "", "info": {}}
            return
        if task is not None and not task.done():
            self._own_server_wake.set()
            return
        self._own_server_task = asyncio.create_task(self._own_server_loop())
        self._tasks.append(self._own_server_task)

    def set_own_server(self, address: str) -> None:
        """Point the client at a different server, applied live."""
        address = str(address or "").strip()
        if address == self.own_server:
            return
        self.own_server = address
        self._drop_own_server_link()
        self.own_server_state = {"state": "connecting" if address else "unconfigured", "error": "", "info": {}}
        self._own_server_wake.set()

    def _drop_own_server_link(self) -> None:
        conn, self._own_server_conn = self._own_server_conn, None
        if conn is not None and self._relay_conn is conn:
            self._relay_conn = None
            self.relay_nid = ""
            self.relay_peer_id = ""

    @classmethod
    def parse_server_address(cls, address: str) -> Tuple[str, int]:
        """``host``, ``host:port``, ``[v6]:port`` or ``tcp://…`` -> (host, port)."""
        raw = str(address or "").strip()
        if raw.startswith("tcp://"):
            raw = raw[len("tcp://"):]
        raw = raw.rstrip("/")
        if not raw:
            raise ValueError("empty server address")
        if raw.startswith("[") and "]" in raw:
            host, _, rest = raw[1:].partition("]")
            port = int(rest[1:]) if rest.startswith(":") and rest[1:] else DEFAULT_TCP_PORT
        elif raw.count(":") == 1:
            host, port_s = raw.split(":", 1)
            port = int(port_s) if port_s else DEFAULT_TCP_PORT
        else:
            host, port = raw, DEFAULT_TCP_PORT
        host = cls._clean_host(host)
        if not host or not 1 <= int(port) <= 65535:
            raise ValueError(f"invalid server address: {address!r}")
        return host, int(port)

    async def _own_server_loop(self) -> None:
        """Stay connected to the user's server and keep it as our relay.

        Everything else in this mode rides that one link: the records of the
        other clients arrive through its gossip, and anybody we cannot dial
        directly is reached through its relay.
        """
        last_info = 0.0
        while self._running and TRANSPORT_SERVER in self._active_scopes():
            delay = self.OWN_SERVER_RETRY
            try:
                if not self.own_server:
                    self.own_server_state = {"state": "unconfigured", "error": "", "info": {}}
                else:
                    conn = self._own_server_conn
                    if conn is None or not conn.alive:
                        self._drop_own_server_link()
                        self.own_server_state = dict(self.own_server_state, state="connecting")
                        conn = await self._connect_own_server()
                    if conn is not None and conn.alive:
                        if self._relay_conn is not conn:
                            await self._register_with_relay(conn, timeout=5.0)
                        now = time.monotonic()
                        if now - last_info >= self.OWN_SERVER_INFO_INTERVAL:
                            last_info = now
                            await conn.send({"action": "server_info", "protocol": "finet/control", "payload": {}})
                        state = "connected" if self._relay_conn is conn else "connected-no-relay"
                        self.own_server_state = dict(self.own_server_state, state=state, error="")
                        delay = 3.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the loop must survive
                logger.debug("own server pass failed", exc_info=True)
                self.own_server_state = dict(self.own_server_state, state="failed", error=str(exc))
            try:
                await asyncio.wait_for(self._own_server_wake.wait(), timeout=delay)
                self._own_server_wake.clear()
            except asyncio.TimeoutError:
                pass

    async def _connect_own_server(self) -> Optional["PeerConnection"]:
        try:
            host, port = self.parse_server_address(self.own_server)
        except ValueError as exc:
            self.own_server_state = {"state": "invalid", "error": str(exc), "info": {}}
            return None
        conn = await self.dial(host, port)
        if conn is None:
            reason = self._dial_error.get((host, port)) or "no answer"
            self.own_server_state = {"state": "failed", "error": reason, "info": {}}
            return None
        self._own_server_conn = conn
        self.own_server_state = {
            "state": "connected-no-relay",
            "error": "",
            "info": {"name": (conn.profile or {}).get("name", "")},
        }
        logger.info("Connected to own server %s (%s)", self.own_server, (conn.profile or {}).get("name", ""))
        return conn

    def own_server_status(self) -> Dict[str, Any]:
        """What the Network settings show about the user's server."""
        state = dict(self.own_server_state)
        conn = self._own_server_conn
        state["address"] = self.own_server
        state["enabled"] = TRANSPORT_SERVER in self._active_scopes()
        state["relay"] = bool(conn is not None and self._relay_conn is conn and conn.alive)
        return state

    def server_info(self) -> Dict[str, Any]:
        """A dedicated server's answer to ``server_info``."""
        clients = len(self.relay_service.clients)
        return {
            "name": self.server_name or self.account.name,
            "clients": clients,
            "peers": sum(1 for c in self.peers.values() if getattr(c, "alive", False)),
            "capacity": self.relay_service.capacity,
            "uptime": int(time.time() - self.started_at),
            "rooms": len(self.hosted_servers),
        }

    async def _send_via_own_server(self, nid: str, packet: Dict[str, Any]) -> bool:
        """Delivery for a client of a user-run server.

        A direct link is used when there is one; otherwise the server relays.
        Dialling the addresses in a gossiped record comes last: behind NAT they
        mostly time out, and the relay path is the one this mode exists for.
        """
        for peer in list(self.peers.values()):
            if (peer.profile or {}).get("nid") == nid and getattr(peer, "alive", False):
                return await peer.send(packet)
        if await self.send_via_relay(nid, packet):
            return True
        return await self._deliver_via_record(self.dht.get_nid(nid), packet)

    async def _bootstrap_loop(self) -> None:
        """Dial the configured bootstrap nodes, recording per-address state.

        The addresses are probed concurrently: a dial to a dead host costs the
        full 5 s connect timeout, and doing that one after another left the
        Settings dialog reading "connecting" for five seconds per address.
        """
        while self._running:
            try:
                if TRANSPORT_BOOTSTRAP in self._active_scopes():
                    addresses = [a for a in list(self.bootstrap) if a]
                    if addresses:
                        await asyncio.gather(
                            *(self._probe_bootstrap(addr) for addr in addresses),
                            return_exceptions=True,
                        )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("_bootstrap_loop pass failed", exc_info=True)
            try:
                # A changed address list wakes us immediately instead of
                # leaving the Settings status stale for a whole interval.
                await asyncio.wait_for(
                    self._bootstrap_wake.wait(), timeout=self.BOOTSTRAP_INTERVAL
                )
                self._bootstrap_wake.clear()
            except asyncio.TimeoutError:
                pass

    async def _probe_bootstrap(self, addr: str) -> None:
        """Dial one bootstrap address and publish the outcome."""
        entry = self.bootstrap_status.setdefault(
            addr, {"state": "idle", "last": 0.0, "error": "", "peer_id": "", "name": ""}
        )
        try:
            host, port = self._parse_tcp_addr(addr)
        except Exception:
            entry.update(state="invalid", error="bad address", last=time.time())
            return
        if entry.get("state") != "connected":
            entry["state"] = "connecting"
        try:
            conn = await self.dial(host, port)
        except Exception as exc:  # noqa: BLE001 - status must never kill the loop
            conn = None
            entry["error"] = str(exc)
        if conn is not None:
            profile = conn.profile or {}
            entry.update(
                state="connected",
                last=time.time(),
                error="",
                peer_id=conn.peer_id,
                name=profile.get("name", ""),
            )
            self.announce_bootstrap_presence()
        else:
            entry.update(
                state="failed",
                last=time.time(),
                error=self._dial_error.get((host, port)) or entry.get("error") or "no answer",
            )

    def _bootstrap_fingerprint(self) -> str:
        """Stable id of the bootstrap set, shared by everyone using it."""
        peers = sorted({a.strip() for a in (self.bootstrap or []) if a.strip()})
        return "|".join(peers)

    def announce_bootstrap_presence(self) -> None:
        """Publish this node under the current bootstrap fingerprint.

        Everyone pointing Fi.Net at the same bootstrap shares this key, so the
        Settings dialog can say how many people are on it — which is otherwise
        impossible to know without a central directory.
        """
        fingerprint = self._bootstrap_fingerprint()
        if not fingerprint:
            return
        self.dht.put(
            bootstrap_key(fingerprint, self.account.nid),
            {
                "nid": self.account.nid,
                "peer_id": self.peer_id,
                "addrs": self._advertised_addresses(str(self.stun_mapping.get("address") or "")),
                "profile": self.profile(),
                "bootstrap": fingerprint,
                "ts": time.time(),
            },
        )

    def bootstrap_users_count(self) -> int:
        """How many distinct Fi.Net nodes share this bootstrap (excluding us)."""
        fingerprint = self._bootstrap_fingerprint()
        if not fingerprint:
            return 0
        prefix = f"/finet/bs/{fingerprint}/"
        # Presence is re-published on every heartbeat, so a record that has not
        # been refreshed is a node that left the group — not somebody to keep
        # describing as a member, and not an entry to hold forever.
        cutoff = time.time() - self.BOOTSTRAP_USERS_TTL
        for nid in [n for n, r in self.bootstrap_users.items()
                    if float((r or {}).get("ts") or 0) < cutoff]:
            del self.bootstrap_users[nid]
        seen = set()
        for key, value in self.dht.scan_prefix(prefix):
            nid = key[len(prefix):]
            if nid and nid != self.account.nid:
                seen.add(nid)
                self.bootstrap_users[nid] = value
        return len(seen)

    def bootstrap_status_snapshot(self) -> Dict[str, Any]:
        """Everything the Settings dialog needs to describe the bootstrap."""
        addresses = []
        for addr in list(self.bootstrap):
            entry = self.bootstrap_status.get(addr) or {}
            addresses.append(
                {
                    "address": addr,
                    "state": entry.get("state", "idle"),
                    "name": entry.get("name", ""),
                    "peer_id": entry.get("peer_id", ""),
                    "error": entry.get("error", ""),
                    "last": entry.get("last", 0.0),
                }
            )
        connected = sum(1 for a in addresses if a["state"] == "connected")
        return {
            "enabled": self.transport_mode == TRANSPORT_BOOTSTRAP,
            "fingerprint": self._bootstrap_fingerprint(),
            "addresses": addresses,
            "connected": connected,
            "users": self.bootstrap_users_count(),
            "state": "connected" if connected else ("failed" if addresses else "unconfigured"),
        }

    # ── status for the UI ────────────────────────────────────────────────────
    def _prune_dead_peers(self) -> None:
        """Drop connections that died without a clean close.

        A peer whose socket vanished but whose ``close()`` never ran would keep
        counting as connected, so the Settings panel would report peers the node
        cannot actually reach — the classic "it says 4 connected but nothing
        works" complaint.
        """
        for pid, conn in list(self.peers.items()):
            if getattr(conn, "alive", True):
                continue
            # A cross-dial may already have replaced this entry with a healthy
            # connection; evicting that one would disconnect a live peer.
            if self.peers.get(pid) is not conn:
                continue
            self.peers.pop(pid, None)
            self._forget_dead_peer(conn)

    def _forget_dead_peer(self, conn: PeerConnection) -> None:
        """Finish the drop path for a connection that died without closing."""
        try:
            self.relay_service.forget(conn)
        except Exception:
            logger.debug("relay forget failed", exc_info=True)
        try:
            self._drop_relay_peers(conn)
        except Exception:
            logger.debug("relay peer drop failed", exc_info=True)
        loop = self._loop
        if loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(
                    self._remove_peer_from_servers(conn), loop
                )
            except Exception:
                logger.debug("server cleanup scheduling failed", exc_info=True)
        # Evict disappeared members from joined Fields right away instead of
        # waiting 90s for their signed heartbeat to time out.
        nid = str((getattr(conn, "profile", None) or {}).get("nid") or "")
        if nid and nid != self.account.nid and self.joined_fields:
            still_alive = any(
                getattr(p, "alive", True)
                and str((getattr(p, "profile", None) or {}).get("nid") or "") == nid
                for p in self.peers.values()
            )
            if not still_alive:
                for fid in list(self.joined_fields.keys()):
                    try:
                        key = field_proto.field_member_key(fid, nid)
                        if self.dht.get(key) is not None:
                            self.dht.delete(key)
                    except Exception:
                        logger.debug("field member eviction failed", exc_info=True)
                if loop is not None:
                    try:
                        loop.call_soon_threadsafe(self._announce_fields)
                    except Exception:
                        pass
        if self.on_peer_lost:
            try:
                self.on_peer_lost(conn.peer_id)
            except Exception:
                logger.debug("on_peer_lost failed", exc_info=True)

    def online_device_ids(self) -> List[str]:
        """Device identifiers of the local installation and live same-account peers."""
        seen: Set[str] = set()
        own_dev = str(getattr(self.account, "device_id", "") or "").strip()
        if own_dev and not self._is_device_revoked(self.account.nid, own_dev, self._sign_public):
            seen.add(own_dev)
        for conn in list(self.peers.values()):
            if not getattr(conn, "alive", True):
                continue
            if str(getattr(conn, "nid", "") or "") != str(self.account.nid):
                continue
            dev_id = str(
                getattr(conn, "device_id", "")
                or (getattr(conn, "profile", None) or {}).get("device_id")
                or ""
            ).strip()
            if dev_id and not self._is_device_revoked(self.account.nid, dev_id, self._sign_public):
                seen.add(dev_id)
        return sorted(seen)

    @staticmethod
    def _device_revoke_key(nid: str, device_id: str) -> str:
        return f"/finet/device-revoke/{nid}/{device_id}"

    @staticmethod
    def _verify_device_revoke(rec: Any, expected_nid: str, expected_sign_pub: str) -> bool:
        if not isinstance(rec, dict) or rec.get("v") != 1:
            return False
        nid = str(rec.get("nid") or "")
        dev_id = str(rec.get("device_id") or "")
        pub = str(rec.get("sign_pub") or "")
        sig = str(rec.get("sig") or "")
        if not nid or not dev_id or not pub or not sig:
            return False
        if expected_nid and nid != expected_nid:
            return False
        if expected_sign_pub and pub != expected_sign_pub:
            return False
        fields = {"v": 1, "nid": nid, "device_id": dev_id, "ts": rec.get("ts"), "sign_pub": pub}
        raw = b"finet.device.revoke.v1|" + json.dumps(
            fields, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return tcrypto.verify_bytes(raw, sig, pub)

    def _is_device_revoked(self, nid: str, device_id: str, sign_pub: str = "") -> bool:
        dev_id = str(device_id or "").strip()
        if not dev_id:
            return False
        if nid == self.account.nid:
            row = devices_mesh.find_device(self.account, dev_id)
            if row and row.get("revoked"):
                return True
        rec = self.dht.get(self._device_revoke_key(nid, dev_id))
        if rec and self._verify_device_revoke(rec, nid, sign_pub or self._nid_sign_pins.get(nid, "")):
            if nid == self.account.nid and devices_mesh.find_device(self.account, dev_id):
                devices_mesh.revoke_device(self.account, dev_id)
            return True
        return False

    def _check_own_device_revoked(self) -> None:
        own_dev = str(getattr(self.account, "device_id", "") or "").strip()
        if own_dev and self._is_device_revoked(self.account.nid, own_dev, self._sign_public):
            if callable(self.on_self_revoked):
                try:
                    self.on_self_revoked(own_dev)
                except Exception:
                    logger.debug("on_self_revoked failed", exc_info=True)
            if self._loop is not None:
                self._spawn_bg(self.stop())

    def revoke_device(self, device_id: str) -> bool:
        """Revoke ``device_id`` locally, publish signed revocation to DHT, and kick live links."""
        dev_id = str(device_id or "").strip()
        if not dev_id or dev_id == str(getattr(self.account, "device_id", "") or "").strip():
            return False
        devices_mesh.revoke_device(self.account, dev_id)
        kick_pkt = None
        if self._sign_private is not None and self._sign_public:
            fields = {
                "v": 1,
                "nid": self.account.nid,
                "device_id": dev_id,
                "ts": time.time(),
                "sign_pub": self._sign_public,
            }
            raw = b"finet.device.revoke.v1|" + json.dumps(
                fields, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
            rec = dict(fields)
            rec["sig"] = tcrypto.sign_bytes(self._sign_private, raw)
            if rec["sig"]:
                self.dht.put(self._device_revoke_key(self.account.nid, dev_id), rec)
                kick_pkt = {"action": "device_revoked", "protocol": "finet/control", "payload": rec}
        kicked: List[Tuple[str, PeerConnection]] = []
        for pid, conn in list(self.peers.items()):
            cdev = str(
                getattr(conn, "device_id", "")
                or (getattr(conn, "profile", None) or {}).get("device_id")
                or ""
            ).strip()
            if str(getattr(conn, "nid", "") or "") == str(self.account.nid) and cdev == dev_id:
                kicked.append((pid, conn))
        for pid, conn in kicked:
            self.peers.pop(pid, None)
            if kick_pkt and self._loop is not None:
                async def _kick(c=conn, pkt=kick_pkt):
                    try:
                        await c.send(pkt)
                    except Exception:
                        pass
                    c.close()
                self._spawn_bg(_kick())
            else:
                conn.close()
            self._forget_dead_peer(conn)
        return True

    async def broadcast_own_devices(self, pkt: Dict[str, Any]) -> int:
        """Send an encrypted sync packet to other live devices of this account."""
        own_dev = str(getattr(self.account, "device_id", "") or "").strip()
        targets = []
        for conn in list(self.peers.values()):
            if not getattr(conn, "alive", True) or not getattr(conn, "encrypted", False):
                continue
            if str(getattr(conn, "nid", "") or "") != str(self.account.nid):
                continue
            cdev = str(getattr(conn, "device_id", "") or "").strip()
            if not cdev or cdev == own_dev:
                continue
            if self._is_device_revoked(self.account.nid, cdev, self._sign_public):
                continue
            targets.append(conn)
        if not targets:
            return 0
        results = await asyncio.gather(*(c.send(pkt) for c in targets), return_exceptions=True)
        return sum(1 for r in results if r is True)

    def network_status(self) -> Dict[str, Any]:
        """A snapshot of how this node is currently reaching the world."""
        # Report only peers we can still talk to, and do not keep a stalled
        # transfer's buffer alive just because nobody is looking at the room.
        self._prune_dead_peers()
        self._prune_relay_buffers()
        rendezvous: Dict[str, Any] = {
            "state": "off",
            "running": False,
            "seeds": 0,
            "responding_nodes": 0,
            "peers_found": 0,
            "lookups": 0,
            "keys": 0,
            "last_lookup": 0.0,
            "last_peers": 0,
            "last_error": "",
            "routers": [],
            "network": self.dht_network,
            # ── Fi.Net visibility on the DHT ──────────────────────────────
            # Defaults for the "rendezvous is off" case; the live values come
            # from ``MainlineRendezvous.status()`` just below.
            "packets_sent": 0,
            "packets_received": 0,
            "finet_peers": 0,
            "finet_peers_recent": 0,
            "presence_pings": 0,
            "last_packet": 0.0,
            # The dedicated Fi.Net frequency, so the panel can show which
            # channel this node is announcing/looking up on.
            "channel": FINET_CHANNEL_ID,
            "channel_key": FINET_CHANNEL,
        }
        if self._rendezvous:
            try:
                rendezvous.update(self._rendezvous.status())
            except Exception:
                pass
        # Two separate truths: how many people we are talking to (authenticated
        # nIDs) and how many endpoints the DHT is advertising.  Reporting the
        # second as "Fi.Net nodes" was the panel's long-standing lie.
        counts = presence_counts(self.peers, rendezvous, self.account.nid)
        return {
            "finet_nodes": counts["nodes"],
            "finet_addresses": counts["addresses"],
            "mode": self.transport_mode,
            "multi_network": self.multi_network,
            "scopes": sorted(self._active_scopes()),
            # ``networks`` below is the Fi.Connections overlay list; these are
            # the discovery methods the node is live on right now.
            "network_methods": self.network_tokens(),
            "dht_network": self.dht_network,
            "dht_routers": self._dht_routers(),
            "dht_servers": list(self.dht_servers),
            "dht": rendezvous,
            "bootstrap": self.bootstrap_status_snapshot(),
            "own_server": self.own_server_status(),
            "nat": dict(self.nat_status),
            "relay": self.relay_status(),
            "port": self.port,
            # Whether another device can actually dial this node right now.
            "fw_ok": bool(getattr(self, "inbound_allowed", True)),
            "public_ip": str(self.stun_mapping.get("address") or ""),
            # Only live connections, split by direction so the panel can say
            # what kind of reachability this node actually has: outbound means
            # we dialled out, inbound means somebody reached us (which is the
            # only real proof we are publicly reachable).
            "peers": sum(1 for c in self.peers.values() if getattr(c, "alive", False)),
            "peers_outbound": sum(1 for c in self.peers.values() if getattr(c, "alive", False) and c.outbound),
            "peers_inbound": sum(1 for c in self.peers.values() if getattr(c, "alive", False) and not c.outbound),
            # How many live links are actually private.  Reported rather than
            # assumed: a peer that did not offer a key stays plaintext.
            "peers_encrypted": sum(1 for c in self.peers.values()
                                   if getattr(c, "alive", False) and getattr(c, "encrypted", False)),
            # Datagram links are encrypted only where the punch carried a key
            # exchange; the count is shown next to the hole count so a
            # still-open plaintext path is visible instead of assumed.
            "udp_encrypted": len(self._udp_sessions),
            # ── guaranteed connectivity ───────────────────────────────────
            # How many DHT endpoints we are working on and how many UDP holes
            # are open right now.  The panel shows them so "the DHT found
            # peers but nothing connects" has a visible answer.
            "punch_targets": len(self._recent_dht_peers),
            "udp_punched": len(self._udp_punched),
            "online_device_ids": self.online_device_ids(),
            "networks": [
                {"id": n.get("id", ""), "name": n.get("name", ""),
                 "online": sum(1 for m in (n.get("members") or []) if m.get("online")),
                 "members": len(n.get("members") or [])}
                for n in self.list_networks()
            ],
        }

    async def _reconnect_loop(self) -> None:
        """Reconnect to bootstrap peers when disconnected."""
        while self._running:
            try:
                if len(self.peers) == 0 and TRANSPORT_BOOTSTRAP in self._active_scopes():
                    for addr in list(self.bootstrap):
                        try:
                            host, port = self._parse_tcp_addr(addr)
                            await self.dial(host, port)
                        except Exception:
                            pass
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("_reconnect_loop pass failed", exc_info=True)
            await asyncio.sleep(20)

    async def _mesh_expand_loop(self) -> None:
        """Dial peers learned from DHT to keep gossip/t2t mesh connected."""
        while self._running:
            try:
                tried = 0
                for item in self.dht.dump_for_gossip(200):
                    if tried >= 5:
                        break
                    value = item.get("value") or {}
                    peer_id = value.get("peer_id")
                    if not peer_id or peer_id == self.peer_id or peer_id in self.peers:
                        continue
                    for addr in value.get("addrs") or []:
                        try:
                            host, port = self._parse_tcp_addr(addr)
                            if host in ("0.0.0.0", "::"):
                                continue
                            conn = await self.dial(host, port)
                            tried += 1
                            if conn:
                                break
                        except Exception:
                            pass
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("_mesh_expand_loop pass failed", exc_info=True)
            # Fi.Connections members are dialled explicitly: unlike a generic
            # DHT record, membership is a promise that these people share a
            # private overlay and should be connected whenever possible.
            try:
                await self._dial_network_members(limit=8)
            except Exception:
                logger.debug("network member dial pass failed", exc_info=True)
            await asyncio.sleep(30)

    async def _heartbeat_loop(self) -> None:
        while self._running:
            try:
                self._save_transport_pins()
                current = self.dht.get_nid(self.account.nid) or {}
                if not self._udp_transport and int(time.time()) % 60 < 5:
                    mapping = await self._discover_stun_mapping()
                    if mapping:
                        self.stun_mapping = mapping
                public_ip = str(self.stun_mapping.get("address") or current.get("public_ip") or "")
                self.dht.put_nid(
                    self.account.nid,
                    {
                        "peer_id": self.peer_id,
                        "addrs": self._advertised_addresses(public_ip),
                        "public_ip": public_ip,
                        "stun": self.stun_mapping,
                        "udp_addrs": self._advertised_udp_addresses(),
                        "profile": self.profile(),
                        "last_seen": time.time(),
                    },
                )
                # Keep Fi.Connections membership + meta records fresh so they gossip.
                try:
                    self._announce_all_networks()
                except Exception:
                    logger.debug("network announce pass failed", exc_info=True)
                # Keep public-server (same-bootstrap) records fresh so they gossip.
                try:
                    self._announce_public_servers()
                except Exception:
                    logger.debug("public server announce pass failed", exc_info=True)
                # Field heartbeats: this is what keeps a field alive while we
                # are in it, and what makes the caretaker election converge.
                try:
                    self._announce_fields()
                except Exception:
                    logger.debug("field announce pass failed", exc_info=True)
                # Publish our presence under the shared bootstrap fingerprint so
                # every node using the same bootstrap can be counted.
                try:
                    self.announce_bootstrap_presence()
                except Exception:
                    logger.debug("bootstrap presence pass failed", exc_info=True)
                # Keep our relay role current and advertised: a node that can accept
                # inbound connections offers itself, one that cannot finds a relay.
                try:
                    self.refresh_role()
                    self.announce_relay_presence()
                    if not self.is_reachable() and self._relay_conn is None:
                        await self.ensure_relay()
                except Exception:
                    logger.debug("relay upkeep failed", exc_info=True)
                # Presence + DHT gossip
                pkt = {
                    "action": "hello",
                    "protocol": "finet/control",
                    "payload": {
                        "profile": self.profile(),
                        "peer_id": self.peer_id,
                        "port": self.announced_port(),
                        "transport_mode": self.transport_mode,
                        "reachable": self.is_reachable(),
                        "relay_nid": self.relay_nid,
                        "dht": self.dht.dump_for_gossip(120, self._gossip_priority()),
                        "topics": [MESH_TOPIC_BAYEVERY],
                    },
                }
                await self.broadcast(pkt)
                # BayEvery presence heartbeat.  Lean on purpose: this packet is
                # also broadcast over UDP, and the pictures are sent once by the
                # start-up beat and again whenever the profile is edited.
                env = self._presence_heartbeat_env()
                packet = {"action": "gossip", "protocol": "finet/gossip", "payload": env}
                await self.broadcast(packet)
                await self._broadcast_udp_known(packet)
            except asyncio.CancelledError:
                raise
            except Exception:
                # A transient failure must not kill the loop.  The
                # heartbeat is what sends anything at all to our established
                # peers, so once it died every read loop hit its idle timeout
                # and dropped us - one failure, then a wave of disconnects.
                logger.warning("heartbeat pass failed", exc_info=True)
            await asyncio.sleep(5)

    def _presence_heartbeat_env(self) -> Dict[str, Any]:
        """A signed BayEvery presence beat.

        The id is chosen *before* the envelope is signed: the signature covers
        ``msg_id``, so rewriting it afterwards makes every beat look forged to
        the receivers and they drop it.  The id stays unique per pass, or
        gossip dedup would swallow beats landing in the same second.
        """
        presence = self._bayevery_presence_payload()
        presence["msg_id"] = f"hb-{self.peer_id}-{uuid.uuid4().hex[:12]}"
        env = self.gossip.make_envelope(MESH_TOPIC_BAYEVERY, presence, self.peer_id)
        self.gossip.remember(env["msg_id"])
        self._cache_gossip(env)
        return env

    def _gossip_priority(self) -> tuple:
        """Key families that must always fit in a gossip export.

        Overlay membership and bootstrap presence are what a peer needs to join
        the same rooms as us, so they outrank the (much more numerous) nID
        records when the export is truncated.
        """
        prefixes: List[str] = [
            "/finet/net/",
            "/finet/bs/",
            "/finet/pub-srv/",
            # Fields are discovered the same way public servers are, and their
            # member heartbeats decide who hosts.  Losing them to the limit
            # would make a room look empty and hand the caretaker role to the
            # one member whose record happened to fit.
            "/finet/field/",
            # Relay records decide whether a hard-NAT user is reachable at all,
            # so they must not be pushed out by nID records either.
            "/finet/relay/",
            "/finet/relay-path/",
        ]
        return tuple(prefixes)

    def _negotiate_encryption(
        self, conn: PeerConnection, hello, initiator: bool, eph_private=None
    ) -> bool:
        """Turn an X25519 handshake into directional session keys.

        Opportunistic on purpose: a peer that does not advertise a key keeps
        speaking plaintext, so an encrypted node still connects to an older one.
        The difference is visible (``conn.encrypted``) rather than assumed.
        Returns whether keys were established.
        """
        if not tcrypto.AVAILABLE or self._enc_private is None:
            return False
        payload = (hello or {}).get("payload") or {}
        peer_pub = payload.get("enc") or ""
        if not peer_pub:
            return False
        peer_eph = payload.get("enc_eph") or ""
        keys = None
        if eph_private is not None and peer_eph:
            # Four-way exchange: the static pair keeps the identity binding, the
            # ephemeral pair is what a stolen long-term key cannot undo.
            keys = tcrypto.derive_session_keys_ephemeral(
                self._enc_private, peer_pub, eph_private, peer_eph, initiator
            )
        if not keys:
            keys = tcrypto.derive_session_keys(self._enc_private, peer_pub, initiator)
        if not keys:
            return False
        conn.enc_send_key, conn.enc_recv_key = keys
        conn.enc_peer_suite = str(payload.get("enc_suite") or "")
        return True

    def _admit_transport(
        self, conn: PeerConnection, hello, initiator: bool, eph_private=None
    ) -> bool:
        """Negotiate transport encryption and refuse silent downgrades.

        A signed hello binds ``enc`` into the signature, so stripping it
        invalidates the handshake.  Independently, a peer that has completed an
        encrypted connection before is never allowed back in the clear — that
        is exactly what a middlebox would try after a reconnect.
        """
        payload = (hello or {}).get("payload") or {}
        advertised = bool(payload.get("enc"))
        encrypted = self._negotiate_encryption(conn, hello, initiator, eph_private)
        if advertised and not encrypted:
            logger.warning("Rejecting %s: encryption was advertised but no key was derived", conn.peer_id)
            return False
        if conn.peer_id in self._enc_peers and not encrypted:
            logger.warning("Rejecting %s: encrypted peer reconnected in plaintext", conn.peer_id)
            return False
        if encrypted and conn.peer_id not in self._enc_peers:
            if len(self._enc_peers) < self.MAX_SIGN_PINS:
                self._enc_peers.add(conn.peer_id)
                self._mark_pins_dirty()
        return True

    def _hello(
        self, eph_out: Optional[Dict[str, Any]] = None, current_sig: bool = False
    ) -> Dict[str, Any]:
        """The handshake hello.

        ``sig`` normally covers the pre-1.3 field set so a 1.2.5 peer accepts
        it; ``sig_eph`` signs the current set for 1.3.1 peers.  ``current_sig``
        puts the current set in ``sig`` as well, which is the only form a 1.3.0
        listener understands — used when answering such a peer or retrying a
        dial that it just rejected.
        """
        if self._enc_private is None:
            self._enc_private, self._enc_public = tcrypto.generate_keypair()
        # A fresh X25519 pair for this one connection.  The public half rides in
        # the signed hello, so nobody on the path can swap it; the private half
        # stays in the caller's local variable until the peer's hello arrives.
        # Per connection, not per node — that is what makes traffic captured
        # today useless after the long-term key leaks tomorrow.
        eph_private, eph_public = tcrypto.generate_keypair()
        if eph_private is not None and eph_out is not None:
            eph_out["private"] = eph_private
        payload = {
            # The handshake is a direct TCP exchange, so it can afford the
            # pictures; the five-second heartbeat keeps the lean profile.
            "profile": self.profile(include_media=True), "peer_id": self.peer_id,
            "device_id": str(getattr(self.account, "device_id", "") or ""),
            # Ephemeral X25519 public key.  A peer that answers with one gets an
            # encrypted link; one that does not stays plaintext, so old clients
            # keep working.
            "enc": self._enc_public,
            # Per-connection X25519 key.  Signed together with ``enc`` above, so
            # an attacker who rewrites it invalidates the hello signature.
            "enc_eph": eph_public,
            # The encryption suite we speak (XChaCha20-Poly1305).  A peer that
            # does not understand it falls back to the older envelope; both are
            # accepted on read, so this is an upgrade, never a gate.
            "enc_suite": tcrypto.ENC_SUITE,
            # What others must dial, so a router that renumbered our port does
            # not turn every inbound connection into a timeout.
            "port": self.announced_port(),
            "transport_mode": self.transport_mode,
            # Tells the other side whether we can be dialled back.  A peer that
            # can, may be asked to relay; a peer that cannot, needs one.
            "reachable": self.is_reachable(),
            "relay_nid": self.relay_nid,
            "dht": self.dht.dump_for_gossip(120, self._gossip_priority()),
            "ts": time.time(),
            "nonce": secrets.token_hex(8),
        }
        if self._sign_private is not None:
            payload["nid"] = self.account.nid
            payload["sign_pub"] = self._sign_public
            # ``sig`` covers the 1.2.5 field set so an older client still
            # accepts the handshake; ``sig_eph`` additionally binds the
            # per-connection key for 1.3+ peers.  Old clients ignore the extra
            # field, and 1.3 verifiers prefer it when present.
            payload["sig"] = tcrypto.sign_hello(
                self._sign_private, payload, legacy=not current_sig
            )
            payload["sig_eph"] = tcrypto.sign_hello(self._sign_private, payload)
        return {"action": "hello", "protocol": "finet/control", "payload": payload}

    def _adopt_connection(self, conn: PeerConnection) -> Optional[PeerConnection]:
        """Both endpoints select the same socket during simultaneous cross-dials.

        Returns ``None`` when the peer is rejected because the connection limit
        has been reached; the caller then closes the socket.
        """
        old = self.peers.get(conn.peer_id)
        if old is None and len(self.peers) >= MAX_PEERS:
            # A peer we have never seen is only accepted while there is room.
            # Replacing a connection for a peer we already know stays allowed,
            # so a cross-dial can always settle on one socket.  Without this
            # cap, a flood of handshakes with fresh peer ids would grow
            # ``self.peers`` without limit.
            logger.warning("Peer limit reached (%d); rejecting %s", MAX_PEERS, conn.peer_id)
            return None
        if old and old.alive:
            other_dev = str(getattr(conn, "device_id", "") or "")
            own_dev = str(getattr(self.account, "device_id", "") or "")
            if conn.nid == self.account.nid and own_dev and other_dev and own_dev != other_dev:
                preferred_outbound = own_dev < other_dev
            else:
                preferred_outbound = self.peer_id < conn.peer_id
            def rank(peer):
                endpoints = sorted(str(peer.writer.get_extra_info(k)) for k in ("sockname", "peername"))
                return (peer.outbound != preferred_outbound, endpoints)
            if rank(old) <= rank(conn):
                conn.close()
                return old
        self.peers[conn.peer_id] = conn
        if old:
            old.close()
        self._track_read_loop(conn)
        if not conn.outbound:
            # Someone opened a connection to us.  That is the only evidence of
            # reachability that is not an inference from a port mapping, so it
            # promotes us to a relay for the nodes that cannot do the same.
            self.note_inbound()
        if self.on_peer:
            address = conn.writer.get_extra_info("peername") or ("", 0)
            profile = conn.profile
            self.on_peer({"peer_id": conn.peer_id, "nid": profile.get("nid", ""),
                          "linklocal": profile.get("linklocal", ""),
                          "name": profile.get("name", conn.peer_id), "host": address[0],
                          "port": conn.listen_port, "mode": "enet", "profile": profile})
        return conn

    def _connection_from_hello(self, hello, reader, writer, outbound=False):
        if not hello or hello.get("action") != "hello":
            return None
        payload = hello.get("payload") or {}
        remote_id, profile = payload.get("peer_id"), payload.get("profile")
        if not isinstance(remote_id, str) or not remote_id or len(remote_id) > 256:
            return None
        if not isinstance(profile, dict) or not isinstance(profile.get("nid"), str):
            return None
        remote_dev_id = str(payload.get("device_id") or profile.get("device_id") or "").strip()
        own_dev_id = str(getattr(self.account, "device_id", "") or "").strip()
        if remote_id == self.peer_id:
            # Same-account multi-device connections share ``peer_id``, so only
            # allow them when they carry a distinct device identifier.
            if not (remote_dev_id and own_dev_id and remote_dev_id != own_dev_id):
                return None
            link_peer_id = f"{remote_id}:{remote_dev_id[:8]}"
        else:
            link_peer_id = remote_id
        signature = payload.get("sig")
        signature_eph = payload.get("sig_eph")
        sign_pub = payload.get("sign_pub")
        if not sign_pub or not (signature or signature_eph):
            # Every node signs its hello (see ``__init__``).  An unsigned one is
            # an impostor's or a downgrade, so nothing it carries is believed.
            logger.warning("Rejected unsigned hello from %s", remote_id)
            return None
        if signature or signature_eph:
            try:
                hello_ts = float(payload.get("ts"))
            except (TypeError, ValueError):
                return None
            if abs(time.time() - hello_ts) > HELLO_MAX_SKEW:
                logger.warning("Rejected hello from %s: stale or future timestamp", remote_id)
                return None
            # 1.3.1 sends a second signature over the canonical form that
            # includes ``enc_eph``; 1.3.0 signed that form under ``sig`` alone,
            # and a 1.2.5 hello has neither ``enc_eph`` nor ``sig_eph``.
            # Whenever an ephemeral key is present, demand a signature that
            # covers it: otherwise an on-path attacker could strip ``sig_eph``
            # from a 1.3.1 hello, leave the legacy ``sig`` valid, and swap in
            # their own session key.  Only a hello without ``enc_eph`` may use
            # the legacy encoding, which is exactly the 1.2.5 shape.
            if signature_eph:
                signature_ok = tcrypto.verify_hello(
                    payload, signature_eph, sign_pub, allow_legacy=False
                )
            elif payload.get("enc_eph"):
                signature_ok = tcrypto.verify_hello(
                    payload, signature, sign_pub, allow_legacy=False
                )
            else:
                signature_ok = tcrypto.verify_hello(
                    payload, signature, sign_pub, allow_legacy=True
                )
            if not signature_ok:
                logger.warning("Rejected hello from %s: bad identity signature", remote_id)
                return None
            nonce_key = f"{link_peer_id}:{payload.get('nonce')}"
            if nonce_key in self._hello_nonces:
                logger.warning("Rejected hello from %s: replayed nonce", remote_id)
                return None
            self._hello_nonces[nonce_key] = time.time()
            if len(self._hello_nonces) > 4096:
                cutoff = time.time() - HELLO_MAX_SKEW
                self._hello_nonces = {k: t for k, t in self._hello_nonces.items() if t >= cutoff}
                if len(self._hello_nonces) > 4096:
                    self._hello_nonces.clear()
            claimed_nid = payload.get("nid")
            if not claimed_nid or claimed_nid != profile.get("nid"):
                logger.warning("Rejected hello from %s: profile nID does not match signature", remote_id)
                return None
            if remote_dev_id and self._is_device_revoked(str(claimed_nid or ""), remote_dev_id, str(sign_pub or "")):
                logger.warning("Rejected hello from revoked device %s", remote_dev_id)
                return None
            pinned = self._peer_sign_keys.get(link_peer_id)
            if pinned and pinned != sign_pub:
                logger.warning("Rejected hello from %s: signing key changed", remote_id)
                return None
            if not self._pin_sign_key(
                str(claimed_nid or profile.get("nid") or ""), str(sign_pub or "")
            ):
                return None
            if not pinned:
                if len(self._peer_sign_keys) >= self.MAX_SIGN_PINS:
                    self._peer_sign_keys.pop(next(iter(self._peer_sign_keys)))
                self._peer_sign_keys[link_peer_id] = sign_pub
                self._mark_pins_dirty()
        conn = PeerConnection(link_peer_id, reader, writer, profile)
        conn.device_id = remote_dev_id
        conn.outbound = outbound
        conn.listen_port = int(payload.get("port", 0))
        if not 1 <= conn.listen_port <= 65535:
            return None
        conn.reachable = bool(payload.get("reachable"))
        conn.relay_nid = str(payload.get("relay_nid") or "")
        self.dht.merge_gossip(payload.get("dht") or [])
        return conn

    async def dial(self, host: str, port: int) -> Optional[PeerConnection]:
        host, port = self._clean_host(host), int(port)
        if not host or not 1 <= port <= 65535:
            return None
        for peer in list(self.peers.values()):
            address = peer.writer.get_extra_info("peername") or ("", 0)
            if peer.alive and address[0] == host and peer.listen_port == port:
                return peer
        key = (host, port)
        pending = self._dialing.get(key)
        if pending:
            return await asyncio.shield(pending)
        task = asyncio.create_task(self._dial_once(host, port))
        self._dialing[key] = task
        try:
            return await asyncio.shield(task)
        finally:
            if task.done():
                self._dialing.pop(key, None)
            else:
                task.add_done_callback(lambda _t: self._dialing.pop(key, None))

    @staticmethod
    def _dial_reason(exc: BaseException) -> str:
        """Turn a dial exception into something a user can act on."""
        if isinstance(exc, asyncio.TimeoutError):
            return "timed out"
        if isinstance(exc, ConnectionRefusedError):
            return "connection refused"
        if isinstance(exc, ConnectionResetError):
            return "connection reset"
        if isinstance(exc, OSError):
            detail = exc.strerror or str(exc)
            return f"network error: {detail}" if detail else "network error"
        return str(exc) or "no answer"

    def _remember_dial_error(self, key: tuple[str, int], reason: str) -> None:
        logger.info("Dial %s:%s failed: %s", key[0], key[1], reason)
        # Bounded: only endpoints we actually dial end up here, but a long-lived
        # node can still accumulate them across a session.
        if len(self._dial_error) > 256:
            self._dial_error.clear()
        self._dial_error[key] = reason

    async def _dial_once(self, host: str, port: int) -> Optional[PeerConnection]:
        key = (host, port)
        # 1.2.5 and 1.3.1 accept the legacy signature.  A 1.3.0 listener knows
        # only the form that covers ``enc_eph`` and closes the socket at once,
        # so one quick retry switches to that form instead of dropping a whole
        # version out of the mesh.  Real timeouts are not retried: they already
        # consumed the five-second hello budget.
        for current_sig in (False, True):
            writer = None
            adopted = False
            sent_hello = False
            started = time.monotonic()
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port, limit=HELLO_MAX_BYTES), timeout=5)
                eph: Dict[str, Any] = {}
                await asyncio.wait_for(
                    write_packet(writer, self._hello(eph, current_sig=current_sig)), timeout=5
                )
                sent_hello = True
                hello = await read_packet(reader, timeout=5)
                if hello is None:
                    if sent_hello and not current_sig and time.monotonic() - started < 3.0:
                        continue
                    self._remember_dial_error(key, "not a Fi.Net peer")
                    return None
                conn = self._connection_from_hello(hello, reader, writer, outbound=True)
                if conn is None:
                    self._remember_dial_error(key, "not a Fi.Net peer")
                    return None
                # Both hellos are plaintext by necessity; encryption starts
                # after them.  We dialled, so we are the initiator.
                if not self._admit_transport(
                    conn, hello, initiator=True, eph_private=eph.get("private")
                ):
                    return None
                lift_read_limit(reader)
                selected = self._adopt_connection(conn)
                adopted = selected is conn
                if adopted:
                    await self._send_recent_gossip(conn)
                    self._dial_error.pop(key, None)
                return selected
            except (OSError, ValueError, TypeError, asyncio.TimeoutError) as exc:
                if sent_hello and not current_sig and time.monotonic() - started < 3.0:
                    continue
                self._remember_dial_error(key, self._dial_reason(exc))
                return None
            finally:
                if writer is not None and not adopted:
                    writer.close()
        return None

    async def _handle_client(self, reader, writer) -> None:
        task = asyncio.current_task()
        self._conn_tasks.append(task)
        adopted = False
        # Both gates run before the first byte of the hello is parsed.  The peer
        # table limit used to be enforced only after a completed handshake, so a
        # single host could open MAX_PEERS sockets and keep each one alive on a
        # byte per read timeout: it never became visible as a peer, yet every
        # other node was refused.
        try:
            peer_host = str(writer.get_extra_info("peername")[0])
        except (TypeError, IndexError, AttributeError, KeyError):
            peer_host = ""
        if len(self.peers) >= MAX_PEERS:
            logger.warning("Peer table is full (%d); refusing a new socket", MAX_PEERS)
            writer.close()
            if task in self._conn_tasks:
                self._conn_tasks.remove(task)
            return
        if peer_host and self._handshake_by_ip.get(peer_host, 0) >= MAX_HANDSHAKES_PER_IP:
            logger.warning(
                "Too many handshakes from %s; refusing another socket", peer_host
            )
            writer.close()
            if task in self._conn_tasks:
                self._conn_tasks.remove(task)
            return
        if sum(self._handshake_by_ip.values()) >= MAX_HANDSHAKES_TOTAL:
            logger.warning("Too many concurrent handshakes; refusing another socket")
            writer.close()
            if task in self._conn_tasks:
                self._conn_tasks.remove(task)
            return
        if peer_host:
            self._handshake_by_ip[peer_host] = self._handshake_by_ip.get(peer_host, 0) + 1
        #: Filled by ``_hello`` with this connection's ephemeral private key.
        eph: Dict[str, Any] = {}
        try:
            hello = await read_packet(reader, timeout=10)
            conn = self._connection_from_hello(hello, reader, writer)
            if conn is None:
                return
            # A 1.3.0 peer signed the enc_eph form under ``sig`` and sends no
            # ``sig_eph``; it cannot verify our usual pre-1.3 signature.  The
            # hello we just verified tells us which form it speaks, so answer
            # in that one.  Ongoing hellos are not signature-checked, so only
            # the handshake needs this switch.
            incoming = hello.get("payload") or {}
            current_sig = bool(incoming.get("enc_eph")) and not incoming.get("sig_eph")
            await asyncio.wait_for(
                write_packet(writer, self._hello(eph, current_sig=current_sig)), timeout=5
            )
            # Our hello went out in the clear, so the exchange is complete and
            # encryption can start.  We answered a dial, so we are the responder.
            if not self._admit_transport(
                conn, hello, initiator=False, eph_private=eph.get("private")
            ):
                return
            lift_read_limit(reader)
            adopted = self._adopt_connection(conn) is conn
            if adopted:
                await self._send_recent_gossip(conn)
        except (OSError, ValueError, TypeError, asyncio.TimeoutError):
            logger.debug("Peer handshake failed", exc_info=True)
        finally:
            if peer_host:
                held = self._handshake_by_ip.get(peer_host, 0) - 1
                if held > 0:
                    self._handshake_by_ip[peer_host] = held
                else:
                    self._handshake_by_ip.pop(peer_host, None)
            if not adopted:
                writer.close()
            if task in self._conn_tasks:
                self._conn_tasks.remove(task)

    async def _dispatch_udp(self, addr, pkt: Dict[str, Any]) -> None:
        action = pkt.get("action")
        protocol = pkt.get("protocol", "")
        payload = pkt.get("payload") or {}
        peer_id = f"udp://{addr[0]}:{addr[1]}"
        # Cheap DoS gate, before any parsing or relaying work.
        if not self._udp_allow(addr):
            return
        # May this sender make us retransmit to everybody we know?  Unknown
        # remote senders are heard but not amplified; see ``_udp_known``.
        relay = self._udp_known(addr)

        # ── NAT hole punching, and the key exchange it carries ──────────────
        # Two nodes that only discovered each other's addresses through the
        # Mainline DHT knock on each other's UDP endpoints.  Whoever's NAT is
        # endpoint-independent (any cone NAT) lets the crossing packets
        # through, after which gossip and t2t flow over the hole directly —
        # sealed, because the knock handed over the datagram key.
        if action in ("punch", "punch_ack"):
            self._on_punch_datagram(addr, action, payload or {})
            return

        key = (str(addr[0]), int(addr[1]))
        pkt = self._open_udp(key, pkt)
        if pkt is None:
            return
        action = pkt.get("action")
        protocol = pkt.get("protocol", "")
        payload = pkt.get("payload") or {}

        if action == "gossip" or protocol == "finet/gossip":
            env = payload if "topic" in payload else payload
            session = self._udp_sessions.get(key) or {}
            if not self._accept_gossip(env, claimed_nid=str(session.get("nid") or "")):
                return
            if self.gossip.ingest(env):
                self._cache_gossip(env)
                if not relay:
                    return
                await self._relay_gossip(env)
                await self._broadcast_udp_known(
                    {"action": "gossip", "protocol": "finet/gossip", "payload": env},
                    exclude_addr=addr, limit=self.GOSSIP_FANOUT,
                )
            return

        if protocol == PROTOCOL_T2T:
            if not self._remember_packet(self._packet_id(pkt)):
                return
            if pkt.get("action") == "file_chunk":
                self._rate_credit(conn, 1.0)
            if not self._is_t2t_targeted_to_me(payload):
                delivered = False
                if payload.get("to_nid"):
                    delivered = await self.send_to_nid(payload.get("to_nid"), pkt)
                elif payload.get("to_linklocal"):
                    delivered = await self.send_to_linklocal(payload.get("to_linklocal"), pkt)
                if not delivered and relay:
                    await self.broadcast(pkt)
                    await self._broadcast_udp_known(pkt, exclude_addr=addr)
                return
            if self.on_packet:
                self.on_packet(peer_id, pkt)
            return

        if protocol == PROTOCOL_SERVER:
            # Server traffic is authenticated over its TCP host connection.
            # Accepting it over UDP bypasses membership and permission checks.
            logger.warning("Dropped unauthenticated server UDP packet from %s", peer_id)
            return

    # ── guaranteed connectivity (DHT punch) ─────────────────────────────────
    #: How often the punch loop may knock on one endpoint.
    PUNCH_INTERVAL = 40.0
    #: Knocks sent per pass; spaced out so one NAT mapping gets several
    #: chances even if the first packet is lost.
    PUNCH_PER_TARGET = 3
    #: A confirmed hole is trusted (and not re-knocked) for this long.
    PUNCH_TTL = 600.0
    #: How long punch bookkeeping is kept for an endpoint nobody has heard from.
    #: These maps are keyed by (host, port) and a source port is free to change,
    #: so without an expiry a long-lived node is a memory leak.
    PUNCH_STATE_TTL = 3600.0
    MAX_PUNCH_STATE = 1024
    #: Endpoints the DHT has not shown for this long are forgotten.
    PUNCH_TARGET_TTL = 1800.0
    #: After a hole opens, TCP is retried a bounded number of times: the same
    #: crossing packets can now reach the listener.
    PUNCH_TCP_RETRIES = 4
    PUNCH_TCP_RETRY_GAP = 120.0
    #: Isolated-node engine cadence.
    CONNECTIVITY_INTERVAL = 60.0

    def _own_endpoints(self) -> Set[Tuple[str, int]]:
        """Our advertised (host, port) pairs, so we never punch ourselves."""
        own: Set[Tuple[str, int]] = set()
        public_ip = str(self.stun_mapping.get("address") or "")
        for addr in self._advertised_addresses(public_ip) + self._advertised_udp_addresses():
            try:
                host, port = self._parse_net_addr(addr, "tcp" if "udp://" not in addr else "udp")
                own.add((host, port))
            except Exception:
                continue
        return own

    # ── datagram (UDP) encryption ───────────────────────────────────────────

    def _check_sign_pin(self, nid: str, sign_pub: str) -> bool:
        """Does this key contradict the nID we already have pinned?

        Read-only on purpose: an entry that merely passes this test has not
        proved anything about its identity yet, so it must not be able to store
        one.  :meth:`_claim_sign_pin` is the step that writes.
        """
        nid = str(nid or "")
        sign_pub = str(sign_pub or "")
        if not nid or not sign_pub:
            return False
        pinned = self._nid_sign_pins.get(nid)
        if pinned and pinned != sign_pub:
            logger.warning(
                "Refusing nID %s…: signing key differs from the pinned one", nid[:12]
            )
            return False
        return True

    #: Pins are trust-on-first-use and never expire, so the table is capped:
    #: past the cap a new identity simply is not pinned.  The signature is what
    #: authenticates an entry; the pin is the extra guard against a re-key.
    MAX_SIGN_PINS = 4096
    #: Pins change once per peer at most, so writes are batched instead of
    #: hitting the disk inside the handshake path.
    PINS_SAVE_INTERVAL = 30.0

    def _load_transport_pins(self) -> None:
        """Restore pins from the previous run.

        Malformed entries are skipped rather than rejecting the whole file: a
        damaged pin store loses the pins it cannot parse, not the ability to
        connect.
        """
        try:
            raw = json.loads(self._pins_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return

        def pairs(key: str) -> List[Tuple[str, str]]:
            table = raw.get(key)
            if not isinstance(table, dict):
                return []
            return [
                (k, v)
                for k, v in table.items()
                if isinstance(k, str) and isinstance(v, str)
                and 0 < len(k) <= 256 and 0 < len(v) <= 256
            ][-self.MAX_SIGN_PINS:]

        for peer_id, key in pairs("peers"):
            self._peer_sign_keys.setdefault(peer_id, key)
        for nid, key in pairs("nids"):
            self._nid_sign_pins.setdefault(nid, key)
        encrypted = raw.get("encrypted")
        if isinstance(encrypted, list):
            for peer_id in encrypted[-self.MAX_SIGN_PINS:]:
                if isinstance(peer_id, str) and peer_id:
                    self._enc_peers.add(peer_id)

    def _mark_pins_dirty(self) -> None:
        self._pins_dirty = True
        self._save_transport_pins()

    def _save_transport_pins(self, force: bool = False) -> None:
        if not self._pins_dirty:
            return
        now = time.monotonic()
        if not force and now - self._pins_saved_at < self.PINS_SAVE_INTERVAL:
            return
        payload = {
            "version": 1,
            "peers": dict(list(self._peer_sign_keys.items())[-self.MAX_SIGN_PINS:]),
            "nids": dict(list(self._nid_sign_pins.items())[-self.MAX_SIGN_PINS:]),
            "encrypted": list(self._enc_peers)[-self.MAX_SIGN_PINS:],
        }
        try:
            self._pins_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._pins_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            try:
                tmp.chmod(0o600)
            except OSError:
                pass
            os.replace(tmp, self._pins_path)
        except OSError:
            logger.warning(
                "Could not save transport pins to %s", self._pins_path, exc_info=True
            )
            return
        self._pins_dirty = False
        self._pins_saved_at = now

    def _claim_sign_pin(self, nid: str, sign_pub: str) -> None:
        """Store the key for an nID a transport has just vouched for."""
        nid = str(nid or "")
        sign_pub = str(sign_pub or "")
        if not nid or not sign_pub or nid in self._nid_sign_pins:
            return
        if len(self._nid_sign_pins) >= self.MAX_SIGN_PINS:
            logger.warning("Signing-key pin table is full; nID %s… not pinned", nid[:12])
            return
        self._nid_sign_pins[nid] = sign_pub
        self._mark_pins_dirty()

    def sign_pin(self, nid: str) -> str:
        """The signing key this node has pinned for ``nid``, if any."""
        return self._nid_sign_pins.get(str(nid or ""), "")

    def _pin_sign_key(self, nid: str, sign_pub: str) -> bool:
        """Check and claim in one step, for a caller that owns the identity.

        Only the handshake paths may use this: they are the places where the
        nID comes out of a signature the node made itself, so believing it is
        not believing a claim inside the payload being validated.
        """
        if not self._check_sign_pin(nid, sign_pub):
            return False
        self._claim_sign_pin(nid, sign_pub)
        return True

    def _dht_sign(self, key: str, value: Dict[str, Any], ts: float) -> Optional[Dict[str, Any]]:
        """Sign a record this node publishes (called by ``DHTStore.put``)."""
        if self._sign_private is None:
            return None
        nid = self.account.nid
        sig = tcrypto.sign_bytes(self._sign_private, canonical_record(key, value, ts, nid))
        if not sig:
            return None
        return {"nid": nid, "sign_pub": self._sign_public, "sig": sig, "ts": ts}

    def _dht_verify(
        self,
        key: str,
        value: Dict[str, Any],
        auth: Any,
        existing_auth: Optional[Dict[str, Any]],
    ) -> bool:
        """May this record, published by somebody else, enter our DHT store?

        Three things must hold: the signature is genuine; the signing key is not
        one that contradicts what we have pinned for that nID; and the publisher
        is the node the key names (``key_owner``) — otherwise anyone could write
        ``/finet/relay/<victim>`` or ``/finet/nid/<victim>`` and steal the
        victim's traffic.  Keys keyed by an object rather than a publisher (a
        network's meta record, a field head, which carries its own creator
        signature) only need to be authentic.
        """
        if not isinstance(auth, dict) or not isinstance(key, str) or not isinstance(value, dict):
            return False
        nid, sign_pub, sig = auth.get("nid"), auth.get("sign_pub"), auth.get("sig")
        for part in (nid, sign_pub, sig):
            if not isinstance(part, str) or not part or len(part) > 256:
                return False
        if not tcrypto.verify_bytes(
            canonical_record(key, value, auth.get("ts"), nid), sig, sign_pub
        ):
            return False
        if not self._check_sign_pin(nid, sign_pub):
            return False
        owner = key_owner(key)
        if owner and owner != nid:
            return False
        if key.startswith("/finet/pub-srv/") and str(value.get("host_nid") or "") != nid:
            return False
        if key.startswith(field_proto.FIELD_PREFIX) and "/m/" not in key:
            if not self._field_creator_trusted(value):
                return False
            existing = self.dht.get(key)
            if isinstance(existing, dict) and field_proto.verify_field(existing):
                existing_pub = str((existing.get("creator") or {}).get("sign_pub") or "")
                incoming_pub = str((value.get("creator") or {}).get("sign_pub") or "")
                if existing_pub and incoming_pub and existing_pub != incoming_pub:
                    return False
        if (
            owner
            and existing_auth
            and existing_auth.get("nid") == nid
            and existing_auth.get("sign_pub") != sign_pub
        ):
            # Same publisher, different key: a re-key is not something a record
            # can announce.  The pinned transport key is the only authority.
            return False
        return True

    def _may_publish_key(self, conn: Any, key: str) -> bool:
        """Whether this link is allowed to write ``key`` into the DHT store.

        ``/finet/nid/<nid>`` is a person's own record: the address inside it is
        what every other node dials for that person.  Accepting that write from
        anybody meant a stranger could claim somebody else's nID and point it at
        their own machine, so a link may publish only the record that carries its
        own nID.  Everything else (server records, relay and bootstrap hints) is
        keyed by the object rather than the publisher and stays open.
        """
        prefix = "/finet/nid/"
        if not isinstance(key, str):
            # The key arrives off the wire: a number or an object here used to
            # reach ``startswith`` and raise inside the packet handler.
            return False
        if not key.startswith(prefix):
            return True
        owner = str((getattr(conn, "profile", None) or {}).get("nid") or "")
        return bool(owner) and str(key) == prefix + owner

    def _accept_gossip(
        self, envelope: Dict[str, Any], claimed_nid: str = ""
    ) -> bool:
        """Authenticate one gossip entry before it is ingested or re-relayed.

        A relay has to be able to forward an entry it cannot author, so the
        publisher signs it and the key is pinned per nID: an entry edited in
        flight — another nickname, status or picture — fails the signature, and
        an impostor re-keying under a nID we have already met fails the pin.

        ``claimed_nid`` is the identity *the transport* proved: the profile nID
        of the encrypted TCP link, or the nID of the datagram session.  Without
        it a pin is only checked, never written — otherwise an entry could pin
        any nID by naming it, and one poisoned pin would blackhole a real node.
        """
        if not isinstance(envelope, dict):
            return False
        if self._byte_size(envelope, self.GOSSIP_MAX_BYTES) > self.GOSSIP_MAX_BYTES:
            logger.warning(
                "Dropped gossip entry %s: over the %d byte limit",
                str(envelope.get("msg_id") or "")[:40], self.GOSSIP_MAX_BYTES,
            )
            return False
        gossip_ts = envelope.get("ts")
        if gossip_ts is not None:
            try:
                age = time.time() - float(gossip_ts)
            except (TypeError, ValueError):
                return False
            if age > GOSSIP_MAX_AGE or age < -GOSSIP_MAX_FUTURE:
                logger.warning(
                    "Dropped gossip entry %s: timestamp outside the accepted window",
                    str(envelope.get("msg_id") or "")[:40],
                )
                return False
        if not verify_envelope(envelope):
            logger.warning(
                "Dropped gossip entry %s: bad or missing signature",
                str(envelope.get("msg_id") or "")[:40],
            )
            return False
        header_nid = str(envelope.get("sender_nid") or "")
        inner = envelope.get("payload")
        inner_nid = str(inner.get("sender_nid") or "") if isinstance(inner, dict) else ""
        if inner_nid and inner_nid != header_nid:
            logger.warning(
                "Dropped gossip entry %s: the header nID and the payload disagree",
                str(envelope.get("msg_id") or "")[:40],
            )
            return False
        sign_pub = str(envelope.get("sign_pub") or "")
        if not self._check_sign_pin(header_nid, sign_pub):
            return False
        if claimed_nid and claimed_nid == header_nid:
            self._claim_sign_pin(header_nid, sign_pub)
        return True

    def _punch_packet(self, action: str) -> Dict[str, Any]:
        """A hole-punch knock or ack, carrying our datagram key under our identity.

        The exchange rides an unauthenticated channel, so it is signed with the
        same Ed25519 key as the hello: whoever can swap this key can read every
        datagram that follows.  The nickname is deliberately not included — a
        knock is a handshake, not an announcement.
        """
        if self._enc_private is None or self._sign_private is None:
            # A node without an unlocked identity cannot sign a key exchange,
            # but it still has to punch: knock with the legacy fields only.
            return {
                "action": action,
                "protocol": "finet/control",
                "payload": {"peer_id": self.peer_id, "nid": self.account.nid},
            }
        payload: Dict[str, Any] = {
            "peer_id": self.peer_id,
            "nid": self.account.nid,
            "enc": self._enc_public,
            "sign_pub": self._sign_public,
            "ts": time.time(),
            "nonce": secrets.token_hex(8),
        }
        # Capability only: the canonical form of the punch is unchanged, so an
        # older peer verifies the signature just fine and simply keeps the
        # envelope format it knows.  Both formats decrypt on our side.
        payload["enc_suite"] = tcrypto.ENC_SUITE
        payload["sig"] = tcrypto.sign_bytes(self._sign_private, tcrypto.punch_canonical(payload))
        return {"action": action, "protocol": "finet/control", "payload": payload}

    def _udp_aad(self, session: Dict[str, Any]) -> bytes:
        """Bind a datagram envelope to the pair it was negotiated between.

        Both ends must compute the same value, so it covers the *pair* of nIDs
        rather than the remote one; a frame sealed for another peer still fails
        its tag.
        """
        pair = sorted({str(self.account.nid or ""), str(session.get("nid") or "")})
        return b"finet.udp.v1|" + "|".join(pair).encode("utf-8")

    def _open_udp_session(self, key: Tuple[str, int], payload: Dict[str, Any]) -> bool:
        """Verify one signed punch and derive the datagram keys for ``key``."""
        if not tcrypto.AVAILABLE or self._enc_private is None:
            return False
        nid = str(payload.get("nid") or "")
        sign_pub = str(payload.get("sign_pub") or "")
        enc = str(payload.get("enc") or "")
        peer_id = str(payload.get("peer_id") or "")
        if not nid or not sign_pub or not enc or not peer_id or peer_id == self.peer_id:
            return False
        if not tcrypto.verify_bytes(
            tcrypto.punch_canonical(payload), str(payload.get("sig") or ""), sign_pub
        ):
            logger.warning("Rejected UDP handshake from %s:%s: bad identity signature", *key)
            return False
        if not self._check_sign_pin(nid, sign_pub):
            logger.warning("Rejected UDP handshake from %s:%s: key was not the pinned one", *key)
            return False
        existing = self._udp_sessions.get(key)
        if existing and existing.get("nid") not in (None, nid):
            # This endpoint already speaks as somebody else.  Accepting the
            # switch would hand a live, known endpoint to a different identity
            # and reset the counters that stop a replay — refuse, and let it
            # through only once the old session has expired.
            logger.warning(
                "Rejected UDP handshake from %s:%s: the endpoint is already a session for nID %s…",
                *key, str(existing.get("nid"))[:12],
            )
            return False
        if existing and existing.get("enc") == enc:
            # Same keys as before: keep the sequence counters running, or a
            # captured frame would look fresh again.
            existing["last"] = time.monotonic()
            return True
        # The role is decided by the peer ids rather than by who knocked first,
        # so both ends agree on the directional keys even when the two knocks
        # cross in the air and neither has seen the other's yet.
        keys = tcrypto.derive_session_keys(
            self._enc_private, enc, initiator=self.peer_id < peer_id, salt=tcrypto.UDP_SALT
        )
        if not keys:
            return False
        self._claim_sign_pin(nid, sign_pub)
        # A re-key from the same identity starts from the counters it already
        # had: replay protection is per endpoint, not per key material.
        session = {
            "send_key": keys[0],
            "recv_key": keys[1],
            "send_seq": int(existing.get("send_seq", 0)) if existing else 0,
            "recv_seq": int(existing.get("recv_seq", 0)) if existing else 0,
            "peer_id": peer_id,
            "nid": nid,
            "enc": enc,
            "sign_pub": sign_pub,
            "enc_suite": str(payload.get("enc_suite") or ""),
            "last": time.monotonic(),
        }
        self._udp_sessions[key] = session
        self._cap_udp_sessions()
        logger.info("Datagram encryption negotiated with %s:%s", *key)
        return True

    #: Concurrent datagram sessions.  An endpoint is only added here after a
    #: handshake signed with a pinned key, but the table still needs a ceiling:
    #: source ports are cheap to rotate.
    MAX_UDP_SESSIONS = 512

    def _cap_udp_sessions(self) -> None:
        """Keep the session table bounded, dropping the least recently used."""
        if len(self._udp_sessions) <= self.MAX_UDP_SESSIONS:
            return
        coldest = sorted(
            self._udp_sessions.items(), key=lambda kv: float(kv[1].get("last") or 0.0)
        )[: len(self._udp_sessions) - self.MAX_UDP_SESSIONS]
        for key, _session in coldest:
            self._udp_sessions.pop(key, None)
        logger.info("Datagram session table full; dropped %d idle session(s)", len(coldest))

    def _prune_udp_state(self, now: Optional[float] = None) -> None:
        """Drop expired punch bookkeeping, then cap what is left.

        Every one of these maps is keyed by an endpoint, and an endpoint is
        something a sender controls: rotating source ports would otherwise grow
        a node's memory for the rest of its life.  A peer that comes back after
        its entry was dropped is not lost — the next knock re-handshakes.
        """
        now = time.monotonic() if now is None else now

        def expire(table: Dict[Any, Any], ttl: float) -> None:
            for key in [
                k for k, ts in table.items()
                if isinstance(ts, (int, float)) and now - float(ts) > ttl
            ]:
                table.pop(key, None)

        expire(self._udp_knock, self.PUNCH_STATE_TTL)
        expire(self._punch_reply, self.PUNCH_STATE_TTL)
        for key, state in list(self._punch_state.items()):
            stamps = [
                float(v) for k, v in state.items()
                if k != "tcp_retries" and isinstance(v, (int, float))
            ]
            if not stamps or now - max(stamps) > self.PUNCH_STATE_TTL:
                self._punch_state.pop(key, None)
        for table in (self._punch_state, self._punch_reply, self._udp_knock):
            while len(table) > self.MAX_PUNCH_STATE:
                table.pop(next(iter(table)))
        for key in [
            k for k, s in self._udp_sessions.items()
            if now - float(s.get("last") or 0.0) > self.PUNCH_TTL
        ]:
            self._udp_sessions.pop(key, None)
        self._cap_udp_sessions()

    def _knock(self, key: Tuple[str, int]) -> None:
        """Ask an endpoint to negotiate datagram keys, at most once per interval."""
        if self._enc_private is None or self._sign_private is None:
            return
        now = time.monotonic()
        if now - float(self._udp_knock.get(key, 0.0) or 0.0) < self.PUNCH_INTERVAL:
            return
        self._udp_knock[key] = now
        self._send_udp_datagram(key, self._punch_packet("punch"))

    def _seal_udp(self, key: Tuple[str, int], packet: Dict[str, Any]) -> Optional[bytes]:
        """Serialise ``packet`` as a datagram envelope, or None without a session."""
        session = self._udp_sessions.get(key)
        if session is None:
            return None
        session["last"] = time.monotonic()
        try:
            plain = json.dumps(packet, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            return None
        session["send_seq"] = int(session["send_seq"]) + 1
        body = tcrypto.seal(
            session["send_key"], plain, session["send_seq"], aad=self._udp_aad(session),
            modern=bool(session.get("enc_suite")),
        )
        if not body:
            logger.warning("Datagram seal failed for %s:%s; nothing sent in the clear", *key)
            return None
        try:
            return json.dumps({tcrypto.ENVELOPE_KEY: body}, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            return None

    def _open_udp(self, key: Tuple[str, int], packet: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Decrypt an inbound datagram, applying the same rules as a TCP link."""
        session = self._udp_sessions.get(key)
        blob = packet.get(tcrypto.ENVELOPE_KEY)
        if session is None:
            if isinstance(blob, str):
                # Somebody sealed to us with keys we do not have — the handshake
                # was lost, so re-knock rather than dropping the traffic for good.
                self._knock(key)
                return None
            return packet
        if not isinstance(blob, str):
            logger.warning(
                "Dropping unencrypted datagram from %s:%s on an encrypted session", *key
            )
            # The peer has not heard our handshake yet, so its frames in that
            # window would otherwise be lost for good: knock so it derives the
            # same keys.  Bounded by the punch cooldown, and a session only
            # exists after a signed exchange, so this is not a reflection.
            self._knock(key)
            return None
        plain = tcrypto.open_envelope(session["recv_key"], blob, aad=self._udp_aad(session))
        if plain is None:
            logger.warning("Dropping undecryptable datagram from %s:%s", *key)
            return None
        seq = tcrypto.envelope_seq(blob)
        if seq is None:
            return None
        if seq <= int(session["recv_seq"]):
            logger.warning("Dropping replayed datagram from %s:%s (seq %d)", *key, seq)
            return None
        session["recv_seq"] = seq
        session["last"] = time.monotonic()
        try:
            decoded = json.loads(plain.decode("utf-8"))
        except Exception:
            return None
        return decoded if isinstance(decoded, dict) else None

    def _send_udp_datagram(self, key: Tuple[str, int], pkt: Dict[str, Any]) -> bool:
        transport = self._udp_transport
        if transport is None or not self._running:
            return False
        try:
            transport.sendto(
                json.dumps(pkt, ensure_ascii=False).encode("utf-8"), key
            )
            return True
        except Exception:
            return False

    def _on_punch_datagram(self, addr, action: str, payload: Dict[str, Any]) -> None:
        """One side of the UDP hole punch, and of the key exchange it carries.

        A ``punch`` knock is answered with exactly one ``punch_ack`` per
        cooldown: the reply is what opens the hole on *our* NAT toward them,
        but knocks from an unresponsive endpoint must not turn into a reply
        flood.  A confirmed hole is remembered, which makes that endpoint a
        "known" UDP peer for relay-amplification purposes and marks the TCP
        path worth one bounded retry.

        Both messages now also carry a signed X25519 key, so the hole that
        opens is a hole we can encrypt through: mesh traffic over UDP is
        sealed from the moment either side has heard the other's key.
        """
        try:
            key = (str(addr[0]), int(addr[1]))
        except Exception:
            return
        if payload.get("peer_id") == self.peer_id or key in self._own_endpoints():
            return
        now = time.monotonic()
        state = self._punch_state.setdefault(key, {})
        if action == "punch_ack":
            sealed = self._open_udp_session(key, payload or {})
            if not sealed:
                # Nothing was verified, so nothing is learned: an unverified ack
                # must not make this endpoint a "known" UDP peer, because that
                # is the status that lets a sender make us relay to everybody.
                logger.debug("Ignored an unverifiable punch ack from %s:%s", *key)
                return
            if not state.get("ack_seen"):
                logger.info("UDP hole open with %s:%s — mesh traffic can flow over UDP", *key)
            state["ack_seen"] = now
            self._udp_punched[key] = now
            return
        # "punch": somebody is knocking on our endpoint.
        sealed = self._open_udp_session(key, payload or {})
        if now - float(self._punch_reply.get(key, 0.0) or 0.0) < 30.0:
            return
        self._punch_reply[key] = now
        # The hole is real either way, so the bounded TCP retry is allowed.
        state["ack_seen"] = now
        if sealed:
            # …and the sender proved who it is, which is the only thing that
            # makes its later datagrams worth re-relaying.
            self._udp_punched[key] = now
        self._send_udp_datagram(key, self._punch_packet("punch_ack"))
        logger.info("UDP punch from %s:%s — replied, the hole is open both ways", *key)

    async def _safe_dial(self, host: str, port: int) -> None:
        """Best-effort dial that never raises into a loop task."""
        try:
            await self.dial(host, port)
        except Exception:
            pass

    async def _punch_loop(self) -> None:
        """Knock on every recently DHT-discovered endpoint until it answers.

        A direct TCP dial to a peer behind an unforwarded home router fails on
        the first try — its NAT drops unsolicited SYNs.  Both sides discovering
        each other on the DHT can still meet over UDP: while each knocks on the
        other's endpoint, whichever NAT is endpoint-independent (any cone NAT)
        lets the crossing datagrams through.  Once a hole is open, mesh traffic
        flows over UDP even though TCP never connected, and TCP itself is
        retried a bounded number of times because the same crossing now
        reaches the listener.
        """
        while self._running:
            try:
                await asyncio.sleep(15.0)
                if not self._running or self._udp_transport is None:
                    continue
                now = time.monotonic()
                for key in [
                    k for k, ts in self._recent_dht_peers.items()
                    if now - ts > self.PUNCH_TARGET_TTL
                ]:
                    del self._recent_dht_peers[key]
                for key in [
                    k for k, ts in self._udp_punched.items()
                    if now - ts > self.PUNCH_TTL
                ]:
                    del self._udp_punched[key]
                self._prune_udp_state(now)
                own = self._own_endpoints()
                knocked = 0
                for key, _seen in list(self._recent_dht_peers.items())[:32]:
                    if key in own or key in self._udp_punched:
                        continue
                    state = self._punch_state.setdefault(key, {})
                    if now - float(state.get("last_knock", 0.0) or 0.0) < self.PUNCH_INTERVAL:
                        continue
                    state["last_knock"] = now
                    for _ in range(self.PUNCH_PER_TARGET):
                        if not self._send_udp_datagram(key, self._punch_packet("punch")):
                            break
                        await asyncio.sleep(0.4)
                        if not self._running:
                            return
                    knocked += 1
                    # A hole that just opened (or a peer that was merely busy)
                    # earns one more TCP attempt — bounded, so a dead endpoint
                    # is not dialled forever.
                    if (
                        state.get("ack_seen")
                        and int(state.get("tcp_retries", 0) or 0) < self.PUNCH_TCP_RETRIES
                        and now - float(state.get("last_tcp_retry", 0.0) or 0.0) > self.PUNCH_TCP_RETRY_GAP
                    ):
                        state["tcp_retries"] = int(state.get("tcp_retries", 0) or 0) + 1
                        state["last_tcp_retry"] = now
                        self._spawn_bg(self._safe_dial(*key))
                if knocked:
                    logger.debug("Punched %d DHT endpoint(s)", knocked)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("punch loop pass failed", exc_info=True)

    async def _connectivity_loop(self) -> None:
        """The engine that makes "connected via the Mainline DHT" a promise.

        Every layer above degrades gracefully and can end up with zero peers:
        discovery sweeps are periodic, dials fail, relays come and go.  While
        the mesh is empty this loop keeps pushing instead of waiting for the
        next multi-minute sweep — force a DHT lookup now, re-dial the
        endpoints discovery recently showed us (both sides of a blocked pair
        do this, so crossing dials meet), and take a relay, which is the
        guaranteed path whenever NAT refuses direct links.
        """
        await asyncio.sleep(10.0)
        while self._running:
            try:
                if self.peers or not self._running:
                    await asyncio.sleep(self.CONNECTIVITY_INTERVAL)
                    continue
                # 1. Do not wait for the slow steady-state sweep.
                if self._rendezvous is not None:
                    try:
                        self._rendezvous.force_lookup()
                    except Exception:
                        pass
                # 2. Re-dial recently discovered endpoints.
                for host, port in list(self._recent_dht_peers.keys())[:8]:
                    self._spawn_bg(self._safe_dial(host, port))
                # 3. A relay is the guarantee when NAT refuses direct links:
                #    keep trying until some reachable node accepts us.
                if not self.is_reachable() and self._relay_conn is None:
                    try:
                        await self.ensure_relay()
                    except Exception:
                        logger.debug("relay ensure failed", exc_info=True)
                logger.debug(
                    "Connectivity pass: %d DHT target(s), %d punched, relay=%s",
                    len(self._recent_dht_peers),
                    len(self._udp_punched),
                    "yes" if self._relay_conn is not None else "no",
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("connectivity loop pass failed", exc_info=True)
            await asyncio.sleep(self.CONNECTIVITY_INTERVAL)

    def _rate_allow(self, conn: PeerConnection) -> bool:
        """Token-bucket one inbound packet.  ``False`` means "flooding".

        Every packet is parsed, so an unthrottled peer can burn the whole event
        loop with legal-looking traffic.  Each connection gets a budget it can
        spend in a burst and then refills; spending it dry is a strike, and
        enough strikes closes the socket.  A normal chat client never comes
        close — even a busy room is single-digit packets per second.
        """
        now = time.monotonic()
        last = getattr(conn, "_rate_last", 0.0) or now
        tokens = getattr(conn, "_rate_tokens", float(PACKET_BURST))
        tokens = min(float(PACKET_BURST), tokens + (now - last) * float(MAX_PACKETS_PER_SEC))
        conn._rate_last = now
        if tokens < 1.0:
            conn._rate_tokens = 0.0
            strikes = getattr(conn, "_rate_strikes", 0) + 1
            conn._rate_strikes = strikes
            if strikes >= RATE_LIMIT_STRIKES:
                logger.warning("Dropping peer %s: packet rate limit exceeded", conn.peer_id)
                conn.close()
            return False
        conn._rate_tokens = tokens - 1.0
        # Strikes are forgiven only once the peer has calmed down.  Resetting on
        # every allowed packet let a sustained flood slightly above the refill
        # rate alternate dropped/allowed packets and never reach the limit.
        if tokens >= PACKET_BURST / 2:
            conn._rate_strikes = 0
        return True

    @staticmethod
    def _rate_credit(conn: PeerConnection, packets: float = 0.0) -> None:
        """Refund budget for traffic we *asked* for.

        A chunked upload is thousands of packets arriving as fast as the sender
        can read them, which is indistinguishable from a flood to a plain token
        bucket — and the sanction for flooding is a disconnect, so a legitimate
        large transfer used to knock the sender out of the room ("the user left"
        in the middle of a send).  Crediting accepted chunks keeps the bucket
        meaningful for *unsolicited* traffic while letting bulk through.
        """
        if conn is None:
            return
        try:
            bonus = float(PACKET_BURST) if packets <= 0 else float(packets)
            conn._rate_tokens = min(
                float(PACKET_BURST) * 2.0, float(getattr(conn, "_rate_tokens", 0.0)) + bonus
            )
            conn._rate_strikes = 0
        except Exception:  # noqa: BLE001 - a missing attribute must not break ingest
            pass

    # ── UDP hardening ───────────────────────────────────────────────────────
    def _udp_allow(self, addr) -> bool:
        """Token-bucket one inbound datagram.  ``False`` means "flooding".

        UDP has no connection to close, so the only sanction available is to
        stop listening to that address for a while.  This is the difference
        between "a peer told us something" and "anybody on the internet can
        make us emit a packet per known peer".
        """
        host = str(addr[0]) if addr else ""
        now = time.monotonic()
        bucket = self._udp_rate.get(host)
        if bucket is None:
            bucket = {"tokens": float(UDP_PACKET_BURST), "last": now}
            self._udp_rate[host] = bucket
        bucket["tokens"] = min(
            float(UDP_PACKET_BURST),
            bucket["tokens"] + (now - bucket["last"]) * float(UDP_MAX_PACKETS_PER_SEC),
        )
        bucket["last"] = now
        if bucket["tokens"] < 1.0:
            bucket["tokens"] = 0.0
            return False
        bucket["tokens"] -= 1.0
        # Keep the table from becoming its own memory leak: an attacker can
        # rotate source addresses, so cap it and drop the quietest entries.
        if len(self._udp_rate) > 4096:
            for key in sorted(self._udp_rate, key=lambda k: self._udp_rate[k]["last"])[:1024]:
                del self._udp_rate[key]
        return True

    def _udp_known(self, addr) -> bool:
        """True when ``addr`` is an endpoint we already have a record for.

        Used to decide whether a datagram may be *relayed*.  An unknown sender
        is still heard (that is how we discover new peers) but cannot make us
        amplify: one inbound packet turning into N outbound packets is exactly
        what makes an open UDP port a DDoS tool.
        """
        if not addr:
            return False
        host, port = str(addr[0]), int(addr[1])
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return False
        # LAN traffic (including broadcast discovery) is inherently local and
        # cannot be amplified beyond the local network.  Named explicitly rather
        # than "anything not global", which would also trust carrier-grade NAT
        # (100.64/10) and the reserved/documentation ranges — address space an
        # attacker can genuinely reach us from.
        if ip.is_loopback or ip.is_link_local:
            return True
        if ip.version == 4 and any(ip in net for net in _LAN_V4):
            return True
        if ip.version == 6 and ip in _LAN_V6:
            return True
        # A punched endpoint answered our hole-punch knock (or knocked us):
        # it is a real Fi.Net node that took part in the handshake, so its
        # datagrams are treated like a connected peer's.
        if (host, port) in self._udp_punched:
            return True
        if time.monotonic() - self._udp_endpoints_ts > self.UDP_ENDPOINTS_TTL:
            self._udp_endpoints = self._known_udp_endpoints()
            self._udp_endpoints_ts = time.monotonic()
        return (host, port) in self._udp_endpoints

    def _known_udp_endpoints(self) -> Set[Tuple[str, int]]:
        """Every UDP endpoint the records we hold say is a Fi.Net node."""
        out: Set[Tuple[str, int]] = set()
        for item in self.dht.dump_for_gossip(200):
            for raw in ((item.get("value") or {}).get("udp_addrs") or []):
                try:
                    out.add(self._parse_net_addr(raw, "udp"))
                except Exception:
                    continue
        return out

    async def _read_loop(self, conn: PeerConnection) -> None:
        while self._running and conn.alive:
            try:
                pkt = await read_packet(conn.reader, timeout=65.0)
                if pkt is None:
                    break
                # Cheap DoS gate: drop the packet before any parsing work.
                if not self._rate_allow(conn):
                    continue
                # Unwrap the encrypted envelope, if this link negotiated one.
                pkt = conn.decrypt_packet(pkt)
                if pkt is None:
                    continue
                try:
                    await self._dispatch(conn, pkt)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # A handler bug or one malformed payload must not drop the
                    # peer: log it and keep the socket alive for the next packet.
                    logger.warning("dispatch error for %s", conn.peer_id, exc_info=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Reached only when reading itself fails (broken socket,
                # oversize/garbled stream); the connection is unusable then,
                # so closing it is correct.
                logger.debug("read loop error for %s", conn.peer_id, exc_info=True)
                break
        conn.close()
        # A cross-dial replaces the peer entry with a newer connection.  This
        # loop belongs to the *old* socket, so it must not evict its healthy
        # successor: popping by peer_id alone used to silently disconnect peers
        # that were actually online (server members and voice signalling then
        # stopped reaching anyone).
        if self.peers.get(conn.peer_id) is not conn:
            return
        self.peers.pop(conn.peer_id, None)
        self.relay_service.forget(conn)
        self._drop_relay_peers(conn)
        await self._remove_peer_from_servers(conn)
        if self.on_peer_lost and conn.peer_id not in self.peers:
            self.on_peer_lost(conn.peer_id)

    async def _handle_relay(self, conn: PeerConnection, payload: Dict[str, Any]) -> None:
        """Relay control traffic: our registrations, and packets forwarded for us.

        ``register`` is only honoured by a node that can actually accept the
        inbound connection the client will need; ``forward`` is handled by
        anybody, which is what lets a packet cross two relays when both ends sit
        behind hard NAT.
        """
        sub = payload.get("sub")

        if sub == "deliver":
            nid = str(payload.get("from") or "")
            inner = payload.get("packet")
            if not nid or not isinstance(inner, dict):
                return
            if inner.get("protocol") == PROTOCOL_T2T and inner.get("action") == "file_chunk":
                self._rate_credit(conn, 1.0)
            # ``from_peer`` is chosen by whoever sent this packet.  It must not
            # name a peer id that already belongs to somebody else, or the inner
            # packet would be dispatched as that peer (a room host, say).
            claimed_peer = str(payload.get("from_peer") or "")
            existing = self.peers.get(claimed_peer) if claimed_peer else None
            if existing is not None:
                owner = str(
                    getattr(existing, "nid", "")
                    or (getattr(existing, "profile", None) or {}).get("nid")
                    or ""
                )
                if owner != nid:
                    logger.warning("Dropped a relayed packet claiming peer id %s", claimed_peer[:24])
                    return
            if nid not in self._relay_peers and len(self._relay_peers) >= MAX_RELAY_PEERS:
                return
            peer = self._relay_peer_for(nid, payload)
            if payload.get("relay_nid"):
                peer.relay_nid = str(payload["relay_nid"])
            # Dispatch exactly as if it had arrived on a socket, so every
            # protocol handler and the UI see a normal peer.
            await self._dispatch(peer, inner)
            return

        if sub == "roster":
            # Who else is on our server.  Without this a client only knows the
            # server itself, so two people on the same VPS could exchange
            # BayEvery but saw each other as offline everywhere else.
            if conn is not self._relay_conn:
                return
            entries = payload.get("clients")
            if not isinstance(entries, list):
                return
            relay_nid = str(payload.get("relay_nid") or self.relay_nid)
            listed: Set[str] = set()
            for entry in entries[:256]:
                if not isinstance(entry, dict):
                    continue
                nid = str(entry.get("nid") or "")
                if not nid or nid == self.account.nid:
                    continue
                listed.add(nid)
                profile = entry.get("profile")
                self._relay_peer_for(
                    nid,
                    {
                        "from_peer": str(entry.get("peer_id") or ""),
                        "relay_nid": relay_nid,
                        "from_profile": profile if isinstance(profile, dict) else {},
                    },
                    from_roster=True,
                )
            # A member who quit the server must disappear again.  Only peers
            # learned from a roster are pruned: a packet-forwarded peer may
            # simply be somebody reachable through this relay, not a client.
            for nid, peer in list(self._relay_peers.items()):
                if (
                    getattr(peer, "from_roster", False)
                    and peer.relay_nid == relay_nid
                    and nid not in listed
                ):
                    peer.close()
                    self._relay_peers.pop(nid, None)
                    if self.peers.get(peer.peer_id) is peer:
                        self.peers.pop(peer.peer_id, None)
                    if self.on_peer_lost:
                        self.on_peer_lost(peer.peer_id)
            return

        if sub == "registered":
            relay_nid = str(payload.get("relay_nid") or "")
            if relay_nid:
                self._adopt_relay(conn, relay_nid, str(payload.get("relay_peer") or ""))
            return

        if sub == "refused":
            refused_by = str(payload.get("relay_nid") or "")
            if refused_by:
                self._relay_attempts[refused_by] = time.time()
            if self._relay_conn is conn:
                self._relay_conn = None
                self.relay_nid = ""
            return

        if sub == "register":
            if self.is_reachable() and self.relay_enabled:
                await self.relay_service.handle(conn, payload)
            return

        if sub in ("forward", "unregister"):
            if sub == "forward":
                inner = payload.get("packet")
                if isinstance(inner, dict) and inner.get("protocol") == PROTOCOL_T2T and inner.get("action") == "file_chunk":
                    self._rate_credit(conn, 1.0)
            await self.relay_service.handle(conn, payload)
            return

    async def _dispatch(self, conn: PeerConnection, pkt: Dict[str, Any]) -> None:
        action = pkt.get("action")
        protocol = pkt.get("protocol", "")
        payload = pkt.get("payload") or {}

        if action == "hello":
            self.dht.merge_gossip(payload.get("dht") or [])
            incoming = payload.get("profile")
            if isinstance(incoming, dict):
                previous = dict(conn.profile or {})
                merged = dict(previous)
                for field, value in incoming.items():
                    # Media keys are explicit on a rich profile: an empty value
                    # means the picture was removed.  Status, description and
                    # the mood are always named by our profiles, so their empty
                    # value clears the old text instead of being a missing one.
                    if (
                        field in ("avatar", "banner")
                        or field in EMPTY_CLEARS_PROFILE_FIELDS
                        or value not in (None, "")
                    ):
                        merged[field] = value if value is not None else ""
                conn.profile = merged
                if merged.get("device_id"):
                    conn.device_id = str(merged.get("device_id") or "")
                # A member who edits their profile sends a rich hello; push the
                # new card to everyone else in the rooms we host right away.
                if ("avatar" in incoming or "banner" in incoming) and any(
                    previous.get(field) != merged.get(field)
                    for field in (
                        "name", "status", "description", "gender",
                        "mood_color", "mood_label", "avatar", "banner",
                    )
                ):
                    for sid, members in list(self.server_members.items()):
                        if conn.peer_id in members and sid in self.hosted_servers:
                            self.server_member_profiles.setdefault(sid, {})[conn.peer_id] = dict(merged)
                            try:
                                await self._broadcast_member_snapshot(sid)
                            except Exception:
                                logger.debug("member snapshot after profile change failed", exc_info=True)
            # Reachability and relay attachment change while the link is up:
            # a node behind NAT confirms inbound access later, and a hard-NAT
            # node picks a relay after we first met it.  The heartbeat repeats
            # these fields, so follow them instead of keeping the handshake
            # snapshot forever — otherwise a peer that later became a usable
            # relay stays invisible to relay routing.
            conn.reachable = bool(payload.get("reachable"))
            conn.relay_nid = str(payload.get("relay_nid") or "")
            port = payload.get("port")
            if isinstance(port, int) and 1 <= port <= 65535:
                conn.listen_port = port
            return

        if protocol == PROTOCOL_RELAY or action == "relay":
            await self._handle_relay(conn, payload)
            return

        if action == "gossip" or protocol == "finet/gossip":
            env = payload if "topic" in payload else payload
            profile_nid = str((conn.profile or {}).get("nid") or "")
            if not self._accept_gossip(env, claimed_nid=profile_nid):
                return
            if self.gossip.ingest(env):
                self._cache_gossip(env)
                # Relay to other peers, to a bounded number of them.
                await self._relay_gossip(env, exclude={conn.peer_id})
            return

        if action == "dht_get":
            key = payload.get("key", "")
            val = self.dht.get(key)
            await conn.send(
                {"action": "dht_put", "protocol": "finet/control",
                 "payload": {"key": key, "value": val, "auth": self.dht.get_auth(key)}}
            )
            return

        if action == "device_revoked":
            if self._verify_device_revoke(payload, self.account.nid, self._sign_public):
                rev_dev = str(payload.get("device_id") or "")
                self.dht.put(self._device_revoke_key(self.account.nid, rev_dev), payload)
                devices_mesh.revoke_device(self.account, rev_dev)
                if rev_dev == str(getattr(self.account, "device_id", "") or ""):
                    logger.warning("Current device %s revoked by owner; stopping node", rev_dev)
                    if callable(self.on_self_revoked):
                        try:
                            self.on_self_revoked(rev_dev)
                        except Exception:
                            logger.debug("on_self_revoked failed", exc_info=True)
                    await self.stop()
            return True

        if action == "dht_put":
            key = payload.get("key")
            if key and payload.get("value") is not None:
                if self._may_publish_key(conn, key):
                    if not self.dht.put_remote(key, payload["value"], payload.get("auth")):
                        logger.debug("Dropped an unsigned or invalid DHT record %s", str(key)[:48])
                    elif isinstance(key, str) and key.startswith(f"/finet/device-revoke/{self.account.nid}/"):
                        self._check_own_device_revoked()
                else:
                    logger.warning(
                        "Refused a DHT write for %s from %s: a peer may publish "
                        "only its own nID record",
                        str(key)[:48], getattr(conn, "peer_id", "?"),
                    )
            return

        if action == "server_info" and protocol == "finet/control":
            if self.dedicated:
                await conn.send({"action": "server_info_reply", "protocol": "finet/control",
                                 "payload": self.server_info()})
            return

        if action == "server_info_reply" and protocol == "finet/control":
            if conn is self._own_server_conn:
                info = {k: payload.get(k) for k in ("name", "clients", "peers", "capacity", "uptime", "rooms")}
                self.own_server_state = dict(self.own_server_state, info=info)
            return

        # Server room relay
        if protocol == PROTOCOL_SERVER:
            if not self._remember_packet(self._packet_id(pkt)):
                return
            _drop_local_paths(payload)
            consumed = await self._handle_server(conn, pkt)
            if not consumed and self.on_packet:
                self.on_packet(conn.peer_id, pkt)
            return

        if protocol == PROTOCOL_T2T:
            if not self._remember_packet(self._packet_id(pkt)):
                return
            if pkt.get("action") == "file_chunk":
                self._rate_credit(conn, 1.0)
            if not self._is_t2t_targeted_to_me(payload):
                delivered = False
                if payload.get("to_nid"):
                    delivered = await self.send_to_nid(payload.get("to_nid"), pkt)
                elif payload.get("to_linklocal"):
                    delivered = await self.send_to_linklocal(payload.get("to_linklocal"), pkt)
                if not delivered:
                    await self.broadcast(pkt, exclude={conn.peer_id})
                    await self._broadcast_udp_known(pkt)
                return
            if self.on_packet:
                self.on_packet(conn.peer_id, pkt)
            return

        if protocol == PROTOCOL_SYNC:
            remote_dev = str(getattr(conn, "device_id", "") or "")
            if (
                not conn.encrypted
                or str(conn.nid or "") != str(self.account.nid)
                or not remote_dev
                or remote_dev == str(getattr(self.account, "device_id", "") or "")
                or self._is_device_revoked(self.account.nid, remote_dev, self._sign_public)
            ):
                return
            if self.on_packet:
                self.on_packet(conn.peer_id, pkt)
            return

        if protocol in (PROTOCOL_BOARD, PROTOCOL_SIGNALING) or action:
            if self.on_packet:
                self.on_packet(conn.peer_id, pkt)

    def remember_server_room_key(self, server_id: str, room_key: str) -> None:
        """Record the key content in ``server_id`` is sealed with."""
        if server_id and room_key:
            self.server_room_keys[str(server_id)] = str(room_key)

    def _room_key(self, server_id: str) -> str:
        sid = str(server_id or "")
        if sid in self.server_room_keys:
            return self.server_room_keys[sid]
        srv = self.hosted_servers.get(sid) or {}
        key = str(srv.get("room_key") or "")
        if key:
            self.server_room_keys[sid] = key
        return key

    def _seal_server_packet(self, server_id: str, pkt: Dict[str, Any]) -> Dict[str, Any]:
        """Seal a content packet with the room key before it leaves the node.

        Routing fields stay outside the ciphertext so the host can relay a
        packet without being able to rewrite it; the room key never travels
        through the DHT.  Packets without a known key (a legacy room restored
        without one) are left alone rather than failing the send.
        """
        action = str(pkt.get("action") or "")
        payload = pkt.get("payload")
        if action not in srv_proto.ROOM_ENCRYPTED_ACTIONS or not isinstance(payload, dict):
            return pkt
        if payload.get("enc") == srv_proto.ROOM_ENVELOPE:
            return pkt
        key = self._room_key(server_id)
        if not key:
            return pkt
        sealed = srv_proto.seal_room_payload(
            key,
            action,
            payload,
            server_id=server_id,
            msg_id=str(pkt.get("id") or ""),
            ts=float(pkt.get("ts") or 0.0),
        )
        if sealed is None:
            logger.warning("Could not seal a %s packet for room %s", action, server_id)
            return pkt
        return {**pkt, "payload": sealed}

    def _open_server_packet(
        self, conn: PeerConnection, action: str, payload: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Return the plaintext payload of a sealed packet, or None."""
        if payload.get("enc") != srv_proto.ROOM_ENVELOPE:
            return payload
        server_id = str(payload.get("server_id") or "")
        key = self._room_key(server_id)
        plain = srv_proto.open_room_payload(key, action, payload) if key else None
        if plain is None:
            logger.warning(
                "Dropped a sealed %s packet for room %s from %s: no key or bad tag",
                action, server_id, conn.peer_id,
            )
        return plain

    async def _handle_server(self, conn: PeerConnection, pkt: Dict[str, Any]) -> bool:
        """Handle one server-protocol packet.  True = the UI must not see it.

        The caller passes anything left over to ``on_packet`` — that is how the
        host's own room window learns a member's message — so a refusal that
        returns falsy is a refusal the host still displays.  Every rejection
        path here returns True; only room events the host accepted fall through.

        ``file_chunk`` relays are consumed here: they are a transport detail,
        and the reassembled ``msg`` is what the UI should see — forwarding the
        raw chunks would show members a stream of binary fragments.
        """
        action = pkt.get("action")
        payload = pkt.get("payload") or {}
        server_id = payload.get("server_id")
        if not server_id:
            return False
        # Room content and the room key itself must never ride a cleartext
        # link.  A peer that could not negotiate transport encryption is
        # refused outright instead of silently falling back.
        if not conn.encrypted:
            if action == "join":
                await conn.send({
                    "action": "join_denied",
                    "protocol": PROTOCOL_SERVER,
                    "payload": {"server_id": server_id, "reason": "encryption required"},
                })
            else:
                logger.warning(
                    "Dropped server %s from %s: the link is not encrypted",
                    action, conn.peer_id,
                )
            return True
        if payload.get("enc") == srv_proto.ROOM_ENVELOPE:
            plain = self._open_server_packet(conn, str(action or ""), payload)
            if plain is None:
                return True
            # Rewrite the caller's packet in place: when this packet is not
            # consumed here, ``_handle_packet`` hands it straight to the UI, so
            # a local rebind would deliver the sealed blob instead of the
            # decrypted payload.
            pkt["payload"] = plain
            payload = plain
        if action == "file_chunk" and payload.get("relay"):
            await self._ingest_relayed_chunk(conn, server_id, payload)
            return True

        if action == "join" and server_id in self.hosted_servers:
            srv = self.hosted_servers[server_id]
            cfg = srv.get("config") or {}
            if payload.get("room_key") != srv.get("room_key"):
                await conn.send({"action": "join_denied", "protocol": PROTOCOL_SERVER,
                                 "payload": {"server_id": server_id, "reason": "invalid room key"}})
                logger.warning("Rejected server join with invalid room key for %s", server_id)
                return True
            # The join packet carries a fresh rich profile.  It may update the
            # media and text fields, but never the identity: only fields on a
            # profile with the same nID as the handshake are accepted.
            profile = dict(conn.profile or {})
            join_profile = payload.get("profile")
            if (
                isinstance(join_profile, dict)
                and join_profile.get("nid")
                and join_profile.get("nid") == profile.get("nid")
            ):
                profile.update(join_profile)
                conn.profile = dict(profile)
            nid = profile.get("nid", "")
            snpid = profile.get("snpid", "")
            ip = ""
            try:
                ip = conn.writer.get_extra_info("peername")[0]
            except Exception:
                pass
            if (
                nid in cfg.get("banlist_nid", [])
                or snpid in cfg.get("banlist_snpid", [])
                or ip in cfg.get("banlist_ip", [])
            ):
                await conn.send(
                    {
                        "action": "join_denied",
                        "protocol": PROTOCOL_SERVER,
                        "payload": {"server_id": server_id, "reason": "banned"},
                    }
                )
                return True
            already_member = conn.peer_id in self.server_members.get(server_id, set())
            self.server_members.setdefault(server_id, set()).add(conn.peer_id)
            self.server_member_profiles.setdefault(server_id, {})[conn.peer_id] = dict(profile)
            await conn.send(
                {
                    "action": "join_ok",
                    "protocol": PROTOCOL_SERVER,
                    "payload": {
                        "server_id": server_id,
                        "config": cfg,
                        "name": srv.get("name"),
                        "network": self.network_tokens(),
                        "history": [
                            srv_proto.strip_attachment_data(p)
                            for p in srv.get("history", [])[-100:]
                        ],
                        "members": self._members_payload(server_id),
                        "boards": srv.get("boards", {}),
                    },
                }
            )
            await self._broadcast_member_snapshot(server_id)
            # Tell the newcomer about any broadcast already in progress.
            # Room state is only broadcast when it *changes*, so without this a
            # member joining mid-demo sees no share at all and has no way to
            # watch it.
            try:
                await self._screen_relay.send_state_to(conn, server_id)
            except Exception:  # noqa: BLE001 - never fail a join over this
                logger.debug("screen state on join failed", exc_info=True)
            # Notify others — but only for a genuinely new member.  A repeat
            # join from somebody already in the room is the reconnect path: it
            # must refresh their membership silently, not look like a second
            # arrival every time a flaky link re-establishes.
            if not already_member:
                name = (conn.profile or {}).get("name") or "peer"
                if srv.get("field"):
                    people = self._room_people(server_id)
                    notice = {
                        "key": "notice_actions_join",
                        "args": {
                            "name": name,
                            "total": len(people),
                            "names": srv_proto.compact_names(list(people.values())),
                        },
                    }
                else:
                    notice = {"key": "notice_member_joined", "args": {"name": name}}
                await self._announce_room(server_id, notice)
            return

        if action in ("msg", "file", "admin", "board_op", "voice", "signal", "file_chunk", "channel", "field_sync_req") and server_id in self.hosted_servers:
            # The host is the authority: only a successfully joined connection
            # may submit room events.  Never trust client-provided permission
            # fields or an arbitrary sender_nid.
            if conn.peer_id not in self.server_members.get(server_id, set()):
                logger.warning("Rejected %s from non-member on server %s", action, server_id)
                return True
            srv = self.hosted_servers[server_id]
            cfg = srv.get("config") or {}
            profile = conn.profile or {}
            if action == "admin":
                logger.warning("Rejected remote admin action on server %s", server_id)
                return True
            if action == "channel":
                # Discord's model, host-checked: the Field's creator shapes the
                # channel list (add, rename, delete, reorder) and a caretaker
                # keeps the room running without being able to touch it.
                creator_nid = str(((srv.get("field") or {}).get("creator") or {}).get("nid") or "")
                if not creator_nid or profile.get("nid") != creator_nid:
                    logger.warning("Rejected a channel request on server %s", server_id)
                    return True
                changed, notice = srv_proto.apply_channel_op(
                    cfg,
                    payload.get("op") or "add",
                    name=payload.get("name") or "",
                    kind=payload.get("kind") or "text",
                    chan=payload.get("chan") or "",
                    index=payload.get("index"),
                    actions_enabled=payload.get("actions_enabled"),
                    actions_admin_only=payload.get("actions_admin_only"),
                )
                if not changed:
                    logger.warning("Rejected a channel request on server %s", server_id)
                    return True
                srv["config"] = cfg
                notice = notice or {"key": "notice_channel_added", "args": {}}
                admin_pkt = srv_proto.make_server_packet(
                    "admin",
                    {"server_id": server_id, "config": cfg, "name": srv.get("name")},
                )
                await self.relay_server(server_id, admin_pkt)
                # The caretaker relay does not send packets back to itself, so
                # push the updated channel list into our own room window too.
                if self.on_packet:
                    self.on_packet(self.peer_id, admin_pkt)
                await self._announce_room(server_id, notice)
                return True
            if action == "field_sync_req":
                try:
                    since_ts = float(payload.get("since_ts") or 0.0)
                except (TypeError, ValueError):
                    since_ts = 0.0
                known = {str(x) for x in (payload.get("known_ids") or []) if x}
                missing = []
                for item in srv.get("history", []) or []:
                    if not isinstance(item, dict):
                        continue
                    mid = str(item.get("id") or "")
                    mts = float(item.get("ts") or 0.0)
                    if mid and mid in known:
                        continue
                    if since_ts and mts and mts < since_ts:
                        continue
                    missing.append(srv_proto.strip_attachment_data(item))
                missing = missing[-200:]
                await conn.send(
                    self._seal_server_packet(
                        server_id,
                        srv_proto.make_server_packet(
                            "field_sync_resp",
                            {"server_id": server_id, "messages": missing},
                        ),
                    )
                )
                return True
            if action == "msg":
                body = payload.get("body", "")
                if not isinstance(body, str) or len(body) > int(cfg.get("max_msg_len", 500) or 500):
                    return True
                if payload.get("sender_nid") != profile.get("nid"):
                    return True
                if srv.get("field"):
                    srv_proto.ensure_field_channels(cfg)
                    text_ids = {
                        c["id"] for c in srv_proto.channels_of(cfg) if c["kind"] == "text"
                    }
                    chan = str(payload.get("chan") or "")
                    payload["chan"] = chan if chan in text_ids else srv_proto.default_text_channel(cfg)
                    if payload["chan"] == srv_proto.ACTIONS_CHANNEL:
                        # #Actions is the host's delivery/action log now.  No
                        # member may post there, and that includes the creator:
                        # the only writer is the host itself.
                        return True
                attachment = payload.get("attachment")
                if attachment:
                    if not isinstance(attachment, dict) or not self._upload_allowed(cfg, attachment):
                        return True
                    try:
                        size = int(attachment.get("size", 0) or 0)
                    except (TypeError, ValueError):
                        return True
                    inline = attachment.get("data_b64")
                    # Inline bytes are kept in the room history and replayed to
                    # every joiner, so their size is bounded separately from the
                    # chunked path.
                    if inline is not None and (
                        not isinstance(inline, str)
                        or len(inline) > SERVER_INLINE_ACCEPT_BYTES * 4 // 3 + 4
                    ):
                        return True
                    if size < 0 or size > self._upload_cap(cfg, attachment):
                        return True
                is_mod = profile.get("snpid") in (cfg.get("moderators") or {})
                creator_nid = str(((srv.get("field") or {}).get("creator") or {}).get("nid") or "")
                is_creator = bool(srv.get("field")) and bool(creator_nid) and creator_nid == str(profile.get("nid") or "")
                if cfg.get("chat_mode") == "staff_only" and not is_mod and not is_creator:
                    return True
            if action == "voice":
                # Media is WebRTC/RTP, not PCM/base64 inside server JSON.
                if not cfg.get("voice_enabled", True) or payload.get("nid") != profile.get("nid"):
                    return True
                if payload.get("sub") not in ("state", "leave", "signal", "screen") or "pcm_b64" in payload:
                    return True
                if payload.get("sub") == "screen":
                    # Screen sharing is its own control plane.  It is handled
                    # here and *not* relayed verbatim: a member whose broadcast
                    # the host refused must not be able to reach the other
                    # clients with a "started sharing" message anyway.  The
                    # relay host broadcasts the authoritative state itself.
                    await self._screen_relay.handle_control(conn, server_id, payload)
                    return True
                if payload.get("sub") == "signal":
                    if payload.get("kind") in SCREEN_KINDS:
                        # Screen signalling is host <-> member only; the host
                        # generates its own signals to viewers, so relaying the
                        # member's copy onward would just be noise.
                        await self._screen_relay.handle_signal(conn, server_id, payload)
                        return True
                    target = payload.get("to_nid")
                    if not isinstance(target, str) or target not in {
                        p.get("nid") for p in self.server_member_profiles.get(server_id, {}).values()
                    }:
                        return True
                    if payload.get("kind") not in ("call_offer", "call_answer", "call_ice", "call_hangup"):
                        return True
                    if not isinstance(payload.get("call_id"), str) or len(payload.get("call_id", "")) > 256:
                        return True
                    if len(str(payload.get("sdp", ""))) > 1_000_000 or len(str(payload.get("candidate", ""))) > 16_384:
                        return True
                elif payload.get("sub") == "state":
                    state = {
                        "sub": "state", "nid": profile.get("nid", ""),
                        "name": profile.get("name", "peer"), "snpid": profile.get("snpid", ""),
                        "chan": str(payload.get("chan") or ""),
                        "speaking": bool(payload.get("speaking", False)),
                        "muted": bool(payload.get("muted", False)),
                        "deafened": bool(payload.get("deafened", False)),
                    }
                    roster = srv.setdefault("voice_members", {})
                    roster[state["nid"]] = state
                    # Relay the *sanitised* state so a member cannot impersonate
                    # another display name inside the room roster.
                    pkt["payload"] = {"server_id": server_id, **state}
                    # A new joiner must learn who is already in voice even if
                    # they have not spoken since this client opened the room.
                    for existing in roster.values():
                        await conn.send(self._seal_server_packet(server_id, {
                            "action": "voice", "protocol": PROTOCOL_SERVER,
                            "payload": {"server_id": server_id, **existing}}))
                    # A ГЧ joiner must also learn which demonstrations are
                    # already running: their state only goes to voice members,
                    # so this is the moment they enter that audience.
                    if self._screen_relay.shares(server_id):
                        await self._screen_relay.send_state_to(conn, server_id)
                elif payload.get("sub") == "leave":
                    srv.setdefault("voice_members", {}).pop(profile.get("nid", ""), None)
            # Persist short history
            if action == "field_sync_req":
                try:
                    since_ts = float(payload.get("since_ts") or 0.0)
                except (TypeError, ValueError):
                    since_ts = 0.0
                known = {str(x) for x in (payload.get("known_ids") or []) if x}
                missing = []
                for item in srv.get("history", []) or []:
                    if not isinstance(item, dict):
                        continue
                    mid = str(item.get("id") or "")
                    mts = float(item.get("ts") or 0.0)
                    if mid and mid in known:
                        continue
                    if since_ts and mts and mts < since_ts:
                        continue
                    missing.append(srv_proto.strip_attachment_data(item))
                missing = missing[-200:]
                await conn.send(
                    self._seal_server_packet(
                        server_id,
                        srv_proto.make_server_packet(
                            "field_sync_resp",
                            {"server_id": server_id, "messages": missing},
                        ),
                    )
                )
                return True
            if action == "msg":
                srv_proto.append_history(srv, payload)
            if action == "file_chunk":
                # The host validates each chunk and passes it on as a relay
                # chunk of its own; the member's packet is never forwarded as is.
                await self.ingest_file_chunk(server_id, payload, conn)
                return True
            if action == "admin":
                cfg = payload.get("config") or {}
                if cfg:
                    srv["config"] = cfg
                if payload.get("name"):
                    srv["name"] = payload.get("name")
                await self._broadcast_member_snapshot(server_id)
            if action == "board_op":
                if not self._apply_hosted_board_packet(conn, server_id, payload):
                    return True
            await self.relay_server(server_id, pkt, exclude={conn.peer_id})
            if action == "msg" and str(payload.get("kind") or "") == "system":
                # ``relay_server`` already handed the host its own copy of a
                # system line; letting ``_dispatch`` deliver it again would show
                # and store the same notice twice.
                return True

    def _apply_hosted_board_packet(self, conn: PeerConnection, server_id: str, payload: Dict[str, Any]) -> bool:
        srv = self.hosted_servers.get(server_id)
        if not srv:
            return False
        cfg = srv.get("config") or {}
        if not cfg.get("boards_enabled", True):
            return False
        profile = conn.profile or {}
        my_nid = str(profile.get("nid") or "")
        sub = payload.get("sub")
        if sub == "create":
            creator_snpid = str(profile.get("snpid") or "")
            is_mod = creator_snpid in (cfg.get("moderators") or {})
            if cfg.get("boards_admin_only", False) and not is_mod:
                return False
            board = payload.get("board") or {}
            board_id = board.get("id") if isinstance(board, dict) else None
            if not isinstance(board_id, str) or not board_id:
                # An accepted create is relayed to the room, so an entry with no
                # usable id would broadcast an empty board nobody can open.
                return False
            # The creator is whoever the encrypted link says it is, not
            # whoever the packet claims: a member must not be able to open
            # a board in somebody else's name.
            board["creator_nid"] = my_nid
            board["creator_name"] = str(profile.get("name") or "")
            board["creator_snpid"] = creator_snpid
            srv.setdefault("boards", {})[board_id] = board
            return True
        if sub == "op":
            op = payload.get("op") or {}
            if not isinstance(op, dict):
                return False
            claimed = str(op.get("author_nid") or "")
            if claimed and claimed != my_nid:
                logger.warning(
                    "Rejected board stroke on %s: %s… signed as %s…",
                    server_id, my_nid[:12], claimed[:12],
                )
                return False
            # Stamped from the handshake, and the relayed packet carries this
            # same dict — so what the other members see is the host's
            # attribution, never the sender's.
            op["author_nid"] = my_nid
            op["author_name"] = str(profile.get("name") or "")
            op["author_color"] = str(profile.get("color") or "#ffffff")
            op["author_snpid"] = str(profile.get("snpid") or "")
            if op.get("tool") == "cursor":
                return True
            board_id = payload.get("board_id") or op.get("board_id")
            if not board_id:
                return False
            board = srv.setdefault("boards", {}).setdefault(
                board_id, {"id": board_id, "title": board_id, "creator_name": "", "ops": []}
            )
            ops = board.setdefault("ops", [])
            op_id = op.get("op_id")
            if not op_id or not any(existing.get("op_id") == op_id for existing in ops[-500:]):
                ops.append(op)
            return True
        return True

    # ── chunked server attachment transfer ──────────────────────────────────
    # A file larger than the inline threshold is split client-side into chunks
    # and sent as ``file_chunk`` packets.  The host never reassembles it: each
    # chunk is validated and passed on to the other members straight away as a
    # ``relay`` chunk, and the members write the chunks to disk.  The host keeps
    # only per-transfer bookkeeping — plus, for a member's upload, a staging
    # file so that its own window can show what was sent.
    #
    # The previous design collected every chunk in memory, joined them,
    # base64-encoded the whole file and relayed it as one ``msg``.  That took
    # about eleven times the file size in RAM and produced a packet larger than
    # MAX_PACKET_BYTES, so sending a big video exhausted the host's memory and
    # disconnected every member of the room.

    #: Concurrent uploads per room, and per sender within it.  Each costs a
    #: bookkeeping entry and, for a member's upload, a staging file.
    MAX_ROOM_TRANSFERS = 8
    MAX_MEMBER_TRANSFERS = 3

    @staticmethod
    def _upload_allowed(cfg: Dict[str, Any], attachment: Dict[str, Any]) -> bool:
        """Whether the room accepts this kind of attachment at all."""
        if attachment.get("is_video"):
            if not cfg.get("videos_enabled", True):
                return False
            try:
                limit = int(cfg.get("max_video_seconds", 0) or 0)
                duration = float(attachment.get("duration") or 0)
            except (TypeError, ValueError):
                return False
            return not (limit > 0 and duration > limit)
        if attachment.get("is_gif"):
            return bool(cfg.get("gifs_enabled", True))
        if attachment.get("is_photo"):
            return bool(cfg.get("photos_enabled", True))
        return bool(cfg.get("files_enabled", True))

    @staticmethod
    def _upload_cap(cfg: Dict[str, Any], attachment: Dict[str, Any]) -> int:
        """Largest attachment of this kind the room accepts.

        Videos follow the administrator's video limit, everything else the file
        limit.  0 means "unlimited", which is still bounded by the hard ceiling.
        """
        key = "max_video_bytes" if attachment.get("is_video") else "max_file_bytes"
        try:
            limit = int(cfg.get(key, 0) or 0)
        except (TypeError, ValueError):
            limit = 0
        return SERVER_CHUNK_MAX_BYTES if limit <= 0 else limit

    async def ingest_file_chunk(
        self,
        server_id: str,
        payload: Dict[str, Any],
        conn: Optional["PeerConnection"] = None,
    ) -> None:
        """Validate one chunk of a room upload and pass it on to the members.

        ``conn`` is the uploading member's connection; ``None`` means the
        host's own upload, which is trusted and already on the host's screen.
        """
        srv = self.hosted_servers.get(server_id)
        if srv is None:
            return
        cfg = srv.get("config") or {}
        file_id = str(payload.get("file_id") or "")
        chunk_size = _declared_chunk_size(payload)
        try:
            index = int(payload.get("index", 0))
            total = int(payload.get("total", 0))
        except (TypeError, ValueError):
            return
        if not file_id or not chunk_size or total < 1 or index < 0 or index >= total:
            return
        # A malicious ``total`` must not describe a transfer larger than any
        # room accepts.
        if total > SERVER_CHUNK_MAX_BYTES // chunk_size + 8:
            return
        if conn is not None and conn.peer_id not in self.server_members.get(server_id, set()):
            return
        chunk_b64 = payload.get("data_b64")
        if not isinstance(chunk_b64, str) or not chunk_b64:
            return
        try:
            chunk = base64.b64decode(chunk_b64, validate=True)
        except Exception:
            return
        if not chunk or len(chunk) > chunk_size:
            return

        sender = conn.peer_id if conn is not None else self.peer_id
        key = (server_id, sender, file_id)
        now = time.monotonic()
        buf = self._chunk_buffers.get(key)
        if buf is not None and now - buf["ts"] > self.RELAY_BUFFER_IDLE_SECONDS:
            self._drop_chunk_buffer(key)
            buf = None
        if buf is None:
            room = sum(1 for k in self._chunk_buffers if k[0] == server_id)
            mine = sum(1 for k in self._chunk_buffers if k[0] == server_id and k[1] == sender)
            if room >= self.MAX_ROOM_TRANSFERS or mine >= self.MAX_MEMBER_TRANSFERS:
                return
            meta = {k: payload.get(k) for k in _CHUNK_META_FIELDS}
            cap = self._upload_cap(cfg, meta)
            if conn is not None:
                profile = conn.profile or {}
                body = meta.get("body") or ""
                if (
                    str(meta.get("sender_nid") or "") != str(profile.get("nid") or "")
                    or not isinstance(body, str)
                    or len(body) > int(cfg.get("max_msg_len", 500) or 500)
                    or not self._upload_allowed(cfg, meta)
                    or (
                        cfg.get("chat_mode") == "staff_only"
                        and profile.get("snpid") not in (cfg.get("moderators") or {})
                    )
                ):
                    logger.warning("Refused a chunked upload from %s on %s", sender, server_id)
                    return
            try:
                declared = int(meta.get("size") or 0)
            except (TypeError, ValueError):
                declared = 0
            if declared > cap:
                return
            buf = {
                "ts": now,
                "total": total,
                "chunk_size": chunk_size,
                "received": 0,
                "bytes": 0,
                "seen": set(),
                "meta": meta,
                "cap": cap,
                "relay_id": f"r{uuid.uuid4().hex}",
                "path": self._open_staging_file(meta.get("name")) if conn is not None else None,
            }
            self._chunk_buffers[key] = buf
        elif buf["total"] != total or buf["chunk_size"] != chunk_size:
            # A second transfer reused the file_id with a different shape;
            # ignore it rather than corrupt the first.
            return
        if index in buf["seen"]:
            return
        if buf["bytes"] + len(chunk) > buf["cap"]:
            # Over the room's limit mid-transfer.  The members drop their
            # partial copy by themselves once no further chunk arrives.
            self._drop_chunk_buffer(key)
            return
        if buf["path"] is not None and not self._disk_has_room(len(chunk)):
            logger.warning("Not enough free disk for an upload from %s; dropping it", sender)
            self._drop_chunk_buffer(key)
            return
        if buf["path"] is not None and not self._write_chunk(buf["path"], index * chunk_size, chunk):
            self._discard_staging(buf)
        is_first_chunk = len(buf["seen"]) == 0
        buf["seen"].add(index)
        buf["received"] += 1
        buf["bytes"] += len(chunk)
        buf["ts"] = now
        # Solicited traffic: a chunk of a transfer the room already accepted
        # must not count against the flood budget, or the sender is kicked.
        self._rate_credit(conn, 1.0)
        if is_first_chunk and total > 1:
            await self.relay_server(
                server_id,
                srv_proto.make_server_packet(
                    "file_uploading",
                    {
                        "server_id": server_id,
                        "file_id": buf["relay_id"],
                        "sender": str(buf["meta"].get("sender") or ""),
                        "name": str(buf["meta"].get("name") or "file"),
                        "size": int(buf["meta"].get("size") or 0),
                        "done": False,
                    },
                ),
            )

        relayed = dict(buf["meta"])
        relayed.update(
            {
                "server_id": server_id,
                "relay": True,
                "file_id": buf["relay_id"],
                "index": index,
                "total": total,
                "chunk_size": chunk_size,
                "data_b64": chunk_b64,
            }
        )
        exclude = {conn.peer_id} if conn is not None else set()
        await self.relay_server(
            server_id, srv_proto.make_server_packet("file_chunk", relayed), exclude=exclude
        )
        if buf["received"] < total:
            return
        if total > 1:
            await self.relay_server(
                server_id,
                srv_proto.make_server_packet(
                    "file_uploading",
                    {"server_id": server_id, "file_id": buf["relay_id"], "done": True},
                ),
            )
        self._chunk_buffers.pop(key, None)
        path = buf.get("path")
        if path is not None:
            self._trim(path, buf["bytes"])
        msg = self._chunk_message(server_id, buf["meta"], buf["bytes"], path)
        if conn is not None:
            # Later joiners learn that a file was posted, but not its bytes:
            # the history is replayed in a single packet.  (The host's own
            # upload is already in the history, entered when it was sent.)
            srv_proto.append_history(srv, srv_proto.strip_attachment_data(msg))
        if path is not None and self.on_packet:
            self.on_packet(self.peer_id, srv_proto.make_server_packet("msg", msg))

    @staticmethod
    def _chunk_message(
        server_id: str, meta: Dict[str, Any], size: int, path: Optional[Path]
    ) -> Dict[str, Any]:
        """The room message a completed chunked transfer stands for."""
        attachment: Dict[str, Any] = {
            "name": str(meta.get("name") or "file"),
            "size": int(size),
            "is_photo": bool(meta.get("is_photo")),
            "is_video": bool(meta.get("is_video")),
            "is_gif": bool(meta.get("is_gif")),
        }
        if path is not None:
            attachment["local_path"] = str(path)
        if meta.get("id"):
            # Without a stable id the receiver digests name+size+first bytes,
            # and two attachments with equal name and size share cached media.
            attachment["id"] = str(meta.get("id"))
        for field in ("duration", "width", "height"):
            if meta.get(field) is not None:
                attachment[field] = meta[field]
        body = str(meta.get("body") or "")
        return {
            "server_id": server_id,
            "kind": "attachment" if not body else "text_with_attachment",
            "body": body,
            "sender": str(meta.get("sender") or "peer"),
            "sender_nid": str(meta.get("sender_nid") or ""),
            "sender_snpid": str(meta.get("sender_snpid") or ""),
            "color": str(meta.get("color") or "#fff"),
            "n_font": str(meta.get("n_font") or "Verdana"),
            "m_font": str(meta.get("m_font") or "Verdana"),
            "id": str(meta.get("id") or uuid.uuid4()),
            "ts": float(meta.get("ts") or time.time()),
            "attachment": attachment,
        }

    def _open_staging_file(self, name: Any) -> Optional[Path]:
        """Create an empty temp file for an incoming transfer, or ``None``."""
        try:
            TEMP_DIR.mkdir(parents=True, exist_ok=True)
            # Keep the real extension: QMediaPlayer (and every other demuxer)
            # picks the container from it, so an extensionless temp file plays
            # as "unsupported format".
            suffix = Path(safe_filename(str(name or "file.bin"))).suffix
            if len(suffix) > 16 or not suffix.startswith("."):
                suffix = ".bin"
            # Keep the staging directory bounded before adding to it.
            self._prune_relay_temp()
            path = TEMP_DIR / f"recv_{uuid.uuid4().hex}{suffix}"
            # Not pre-sized: extending the file to the declared total reserved
            # the whole size on disk before a single byte had arrived.
            path.touch()
            return path
        except Exception:
            logger.debug("Could not open a staging file", exc_info=True)
            return None

    @staticmethod
    def _disk_has_room(nbytes: int, reserve: int = 512 * 1024 * 1024) -> bool:
        """Whether ``nbytes`` more can be staged while keeping ``reserve`` free."""
        try:
            import shutil

            probe = Path(TEMP_DIR)
            while not probe.exists() and probe != probe.parent:
                probe = probe.parent
            return shutil.disk_usage(probe).free - nbytes > reserve
        except Exception:  # noqa: BLE001 - an unreadable volume must not block transfers
            return True

    @staticmethod
    def _write_chunk(path: Path, offset: int, chunk: bytes) -> bool:
        try:
            with open(path, "r+b") as fh:
                fh.seek(offset)
                fh.write(chunk)
            return True
        except Exception:
            logger.debug("Could not write a chunk to %s", path, exc_info=True)
            return False

    @staticmethod
    def _trim(path: Path, size: int) -> None:
        try:
            with open(path, "r+b") as fh:
                fh.truncate(size)
        except Exception:
            logger.debug("Could not trim %s", path, exc_info=True)

    @staticmethod
    def _discard_staging(buf: Dict[str, Any]) -> None:
        path, buf["path"] = buf.get("path"), None
        if path:
            try:
                Path(path).unlink(missing_ok=True)
            except Exception:  # noqa: BLE001 - a stale temp file is not fatal
                pass

    def _drop_chunk_buffer(self, key: tuple) -> None:
        buf = self._chunk_buffers.pop(key, None)
        if buf:
            self._discard_staging(buf)

    def remember_server_host(self, server_id: str, peer_id: str) -> None:
        """Record which peer hosts ``server_id``, so its relay can be trusted."""
        if server_id and peer_id:
            self.server_hosts[str(server_id)] = str(peer_id)

    # NOTE: there is deliberately no ``forget_server_host``.  Nothing in the app
    # leaves a joined room — closing the window keeps you in it so messages keep
    # arriving — so such a method would have no caller, and an uncalled cleanup
    # is worse than none: it reads as if the leak is handled.  The leak it would
    # have covered (an abandoned transfer's buffer and staged file) is handled by
    # ``_prune_relay_buffers`` instead, which does not depend on anyone leaving.

    #: A transfer that has seen no chunk for this long is abandoned.  The ingest
    #: side applies the same window, but only when the *next* chunk arrives — a
    #: transfer that simply stops would otherwise hold its bookkeeping and its
    #: staged file until the process exits.
    RELAY_BUFFER_IDLE_SECONDS = 120

    def _prune_relay_buffers(self) -> None:
        """Release transfers that stopped sending.

        Cheap (no filesystem scan) so it can run on the status tick.
        """
        now = time.monotonic()
        for key, buf in list(self._relay_buffers.items()):
            if now - float(buf.get("ts") or 0.0) > self.RELAY_BUFFER_IDLE_SECONDS:
                self._drop_relay_buffer(key)
        for key, buf in list(self._chunk_buffers.items()):
            if now - float(buf.get("ts") or 0.0) > self.RELAY_BUFFER_IDLE_SECONDS:
                self._drop_chunk_buffer(key)

    def _prune_relay_temp(self) -> None:
        """Bound the disk used by received attachments.

        These are staged in TEMP_DIR and can be gigabytes each, so unlike a
        cached thumbnail they cannot simply be left behind.  Anything past the
        TTL is removed, then the oldest leftovers are dropped until the
        directory fits the cap — but nothing younger than the minimum-keep
        window is touched, and never a file a transfer is still writing.
        """
        self._prune_relay_buffers()
        active = {
            str(buf.get("path"))
            for buf in list(self._relay_buffers.values()) + list(self._chunk_buffers.values())
            if buf.get("path")
        }
        try:
            entries = []
            for path in TEMP_DIR.glob("recv_*"):
                if not path.is_file() or str(path) in active:
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                entries.append((stat.st_mtime, stat.st_size, path))
        except Exception:  # noqa: BLE001 - pruning is best-effort
            return
        if not entries:
            return
        now = time.time()
        entries.sort()  # oldest first

        # 1. Age: anything past the TTL is stale by definition.
        kept = []
        for mtime, size, path in entries:
            if now - mtime > RELAY_TEMP_TTL_SECONDS:
                try:
                    path.unlink(missing_ok=True)
                    continue
                except OSError:
                    pass
            kept.append((mtime, size, path))

        # 2. Size: drop the oldest that are old enough to be safe to drop.
        total = sum(size for _, size, _ in kept)
        for mtime, size, path in kept:
            if total <= RELAY_TEMP_MAX_BYTES:
                break
            if now - mtime < RELAY_TEMP_MIN_KEEP_SECONDS:
                # Still plausibly in use; the cap yields to that.
                continue
            try:
                path.unlink(missing_ok=True)
                total -= size
            except OSError:
                pass

    def _drop_relay_buffer(self, key: tuple) -> None:
        buf = self._relay_buffers.pop(key, None)
        if buf:
            self._discard_staging(buf)

    async def _ingest_relayed_chunk(
        self, conn: "PeerConnection", server_id: str, payload: Dict[str, Any]
    ) -> None:
        """Write one chunk the host relayed (see ``ingest_file_chunk``) to disk.

        Only the room's host may do this — a chunk relay makes us write a file,
        so an unauthenticated peer must not be able to trigger it.  Chunks are
        written at their own offsets in a temp file, which keeps memory bounded
        (a multi-gigabyte attachment is never resident) and makes out-of-order
        arrival harmless.

        On completion the message is delivered like a normal ``msg``, carrying
        ``local_path`` instead of ``data_b64`` — the same shape a sender's own
        large attachment has, so every consumer already handles it.
        """
        if self.server_hosts.get(str(server_id)) != conn.peer_id:
            logger.debug("Ignored relayed chunk for %s from non-host %s", server_id, conn.peer_id)
            return
        file_id = str(payload.get("file_id") or "")
        chunk_size = _declared_chunk_size(payload)
        try:
            index = int(payload.get("index", 0))
            total = int(payload.get("total", 0))
        except (TypeError, ValueError):
            return
        if not file_id or not chunk_size or total < 1 or index < 0 or index >= total:
            return
        if total > SERVER_CHUNK_MAX_BYTES // chunk_size + 8:
            return
        chunk_b64 = payload.get("data_b64")
        if not isinstance(chunk_b64, str) or not chunk_b64:
            return
        try:
            chunk = base64.b64decode(chunk_b64, validate=True)
        except Exception:
            return
        if not chunk or len(chunk) > chunk_size:
            return

        key = (server_id, file_id)
        now = time.monotonic()
        buf = self._relay_buffers.get(key)
        if buf and now - buf["ts"] > self.RELAY_BUFFER_IDLE_SECONDS:
            self._drop_relay_buffer(key)
            buf = None
        if buf is None:
            mine = sum(1 for k in self._relay_buffers if k[0] == server_id)
            if mine >= self.MAX_ROOM_TRANSFERS:
                return
            path = self._open_staging_file(payload.get("name"))
            if path is None:
                return
            buf = {
                "ts": now,
                "total": total,
                "chunk_size": chunk_size,
                "received": 0,
                "bytes": 0,
                "seen": set(),
                "path": path,
                "meta": {k: payload.get(k) for k in _CHUNK_META_FIELDS},
            }
            self._relay_buffers[key] = buf
        elif buf["total"] != total or buf["chunk_size"] != chunk_size:
            return

        if index in buf["seen"]:
            return
        # The host is not trusted with our disk: a transfer may not outgrow the
        # size it declared (or the global ceiling), nor the free space we have.
        try:
            declared = int(buf["meta"].get("size") or 0)
        except (TypeError, ValueError):
            declared = 0
        limit = declared if 0 < declared <= SERVER_CHUNK_MAX_BYTES else SERVER_CHUNK_MAX_BYTES
        if buf["bytes"] + len(chunk) > limit or not self._disk_has_room(len(chunk)):
            logger.warning("Dropped an oversized relayed transfer from host %s", conn.peer_id)
            self._drop_relay_buffer(key)
            return
        if not self._write_chunk(buf["path"], index * chunk_size, chunk):
            self._drop_relay_buffer(key)
            return
        buf["seen"].add(index)
        buf["received"] += 1
        buf["bytes"] += len(chunk)
        buf["ts"] = now
        # Solicited traffic: it must not count against the flood budget, or the
        # receiver would drop the host mid-transfer.
        self._rate_credit(conn, 1.0)
        if buf["received"] < buf["total"]:
            return

        del self._relay_buffers[key]
        path = buf["path"]
        self._trim(path, int(buf["bytes"]))
        msg = self._chunk_message(server_id, buf["meta"], int(buf["bytes"]), path)
        # Delivered *as the host*, not as ourselves.  ``msg`` is
        # host-authoritative in ServerService (``_from_host``), so injecting it
        # with our own peer_id would be dropped as a forged room event — and
        # the host is the truthful author here anyway: it is the peer that
        # relayed these chunks to us over its own connection.
        if self.on_packet:
            origin = self.server_hosts.get(str(server_id)) or self.peer_id
            self.on_packet(origin, srv_proto.make_server_packet("msg", msg))

    async def relay_server(
        self, server_id: str, pkt: Dict[str, Any], exclude: Optional[Set[str]] = None
    ) -> None:
        exclude = exclude or set()
        original = pkt.get("payload") if isinstance(pkt.get("payload"), dict) else {}
        plain_pkt = pkt
        pkt = self._seal_server_packet(server_id, pkt)
        if pkt.get("action") == "voice" and server_id in self.hosted_servers:
            payload = original
            roster = self.hosted_servers[server_id].setdefault("voice_members", {})
            if payload.get("sub") == "state" and payload.get("nid"):
                roster[payload["nid"]] = dict(payload)
            elif payload.get("sub") == "leave":
                roster.pop(payload.get("nid", ""), None)
        members = self.server_members.get(server_id, set())
        targets = [
            self.peers[pid]
            for pid in list(members)
            if pid not in exclude and self.peers.get(pid)
        ]
        delivered: Set[str] = set()
        if targets:
            # Fan out concurrently.  Sequential awaits let one stalled viewer
            # block every other member (and the heartbeat behind it), which
            # tripped the 65 s read timeout and kicked healthy peers in waves.
            results = await asyncio.gather(
                *(peer.send(pkt) for peer in targets), return_exceptions=True
            )
            for peer, result in zip(targets, results):
                if result is True:
                    delivered.add(peer.peer_id)
        if plain_pkt.get("action") == "msg":
            if str(original.get("kind") or "") == "system":
                self._deliver_room_system(server_id, plain_pkt)
            await self._log_room_delivery(server_id, original, delivered)

    def _deliver_room_system(self, server_id: str, pkt: Dict[str, Any]) -> None:
        """Show a host-written system line in the host's own window.

        A relay has no inbound copy of itself: the fan-out reaches members only,
        so the host used to miss its own notices unless it reopened the room.
        The callback is also what stores the line; the fallback keeps a node
        without a UI (tests, headless use) from losing it.
        """
        srv = self.hosted_servers.get(server_id)
        if not srv:
            return
        if self.on_packet:
            try:
                self.on_packet(self.peer_id, pkt)
                return
            except Exception:
                logger.debug("room system callback failed", exc_info=True)
        srv_proto.append_history(srv, pkt.get("payload") or {})

    def _room_people(self, server_id: str) -> Dict[str, str]:
        """nID -> display name for the host and every joined member."""
        people: Dict[str, str] = {}

        def add(nid: Any, name: Any) -> None:
            key = str(nid or "").strip()
            if not key:
                return
            label = " ".join(str(name or key).split())[:80] or key
            people.setdefault(key, label)

        add(getattr(self.account, "nid", ""), getattr(self.account, "name", ""))
        profiles = self.server_member_profiles.get(server_id) or {}
        for peer_id in self.server_members.get(server_id, set()):
            profile = profiles.get(peer_id) or {}
            add(profile.get("nid") or peer_id, profile.get("name") or peer_id)
        for peer_id, profile in profiles.items():
            add(profile.get("nid") or peer_id, profile.get("name") or peer_id)
        return people

    async def _log_room_delivery(
        self, server_id: str, payload: Dict[str, Any], delivered: Set[str]
    ) -> None:
        """Write one delivery line to a Field's read-only ``#Actions`` log.

        The host is the only machine that sees the whole fan-out, so it is the
        only one that can say truthfully how many members received a line.  The
        note is a normal system message: clients persist it with the room
        history and render it in the log instead of a chat channel.
        """
        srv = self.hosted_servers.get(server_id)
        if not srv or not srv.get("field"):
            return
        if str(payload.get("kind") or "") == "system":
            return
        if str(payload.get("chan") or "") == srv_proto.ACTIONS_CHANNEL:
            return
        cfg = srv.get("config") or {}
        if not cfg.get("actions_enabled", True):
            return
        sender_nid = str(payload.get("sender_nid") or "")
        sender_name = " ".join(str(payload.get("sender") or "?").split()) or "?"
        people = self._room_people(server_id)
        if sender_nid:
            people.setdefault(sender_nid, sender_name)
        if len(people) < 2:
            # A solo room has no delivery to report; logging every line would
            # turn the audit log into a duplicate of the chat.
            return
        profiles = self.server_member_profiles.get(server_id) or {}
        delivered_ids = {str(getattr(self.account, "nid", "") or "")}
        if sender_nid:
            delivered_ids.add(sender_nid)
        for peer_id in delivered:
            profile = profiles.get(peer_id) or {}
            delivered_ids.add(str(profile.get("nid") or peer_id))
        delivered_ids.discard("")
        delivered_names = [
            name for nid, name in people.items() if nid in delivered_ids
        ]
        failed_names = [
            name for nid, name in people.items() if nid not in delivered_ids
        ]
        args: Dict[str, Any] = {
            "sender": sender_name,
            "delivered": len(delivered_names),
            "total": len(people),
            "names": srv_proto.compact_names(delivered_names),
            "failed": srv_proto.compact_names(failed_names),
        }
        channel_id = str(payload.get("chan") or "")
        channel = srv_proto.channel_by_id(cfg, channel_id) or {}
        label = str(channel.get("name") or "")
        if label:
            args["channel"] = label
        else:
            args["channel_key"] = "chan_general"
        key = (
            "notice_actions_delivery_all"
            if not failed_names
            else "notice_actions_delivery_partial"
        )
        await self._emit_room_action(server_id, {"key": key, "args": args})

    async def _emit_room_action(self, server_id: str, notice: Dict[str, Any]) -> None:
        """Append one host-authored system line to the Field's ``#Actions``."""
        srv = self.hosted_servers.get(server_id)
        if not srv or not srv.get("field"):
            return
        cfg = srv.get("config") or {}
        if not cfg.get("actions_enabled", True):
            return
        pkt = srv_proto.actions_packet(notice, server_id)
        # ``relay_server`` hands system lines to the host's own window and
        # storage as well as to the members, so one path keeps the log complete.
        await self.relay_server(server_id, pkt)

    async def _announce_room(self, server_id: str, notice: Dict[str, Any]) -> None:
        """Route a room system line to ``#Actions`` or to the general chat.

        Servers have no audit channel, and a Field whose creator switched the
        log off still needs to show the event, so both fall back to a normal
        system message in the room.
        """
        srv = self.hosted_servers.get(server_id)
        if srv and srv.get("field"):
            cfg = srv.get("config") or {}
            if cfg.get("actions_enabled", True):
                await self._emit_room_action(server_id, notice)
                return
        pkt = srv_proto.system_message(notice=notice)
        pkt["payload"]["server_id"] = server_id
        await self.relay_server(server_id, pkt)

    def _on_bayevery_envelope(self, envelope: Dict[str, Any]) -> None:
        if self.on_packet:
            self.on_packet(
                envelope.get("sender", ""),
                {"action": "bayevery", "protocol": "finet/gossip", "payload": envelope},
            )

    async def _send_udp_addr(self, addr: str, packet: Dict[str, Any]) -> bool:
        if not self._udp_transport:
            return False
        try:
            host, port = self._parse_net_addr(addr, "udp")
        except Exception:
            return False
        key = (host, port)
        # Sealed whenever we hold keys for this endpoint.  Without keys we ask
        # for them and let the legacy frame through — a peer that has never
        # taken part in the handshake is assumed to be an old client, not an
        # attacker.  A session that exists but cannot seal is never downgraded.
        data = self._seal_udp(key, packet)
        if data is None:
            if key in self._udp_sessions:
                return False
            self._knock(key)
            try:
                data = json.dumps(packet, ensure_ascii=False).encode("utf-8")
            except (TypeError, ValueError):
                return False
        if len(data) > MAX_UDP_PACKET_BYTES:
            return False
        try:
            self._udp_transport.sendto(data, (host, port))
            return True
        except Exception:
            return False

    async def _broadcast_udp_known(
        self, packet: Dict[str, Any], exclude_addr=None, limit: Optional[int] = None
    ) -> None:
        sent: Set[str] = set()
        for item in self.dht.dump_for_gossip(200):
            if limit is not None and len(sent) >= limit:
                break
            value = item.get("value") or {}
            for addr in value.get("udp_addrs") or []:
                if addr in sent:
                    continue
                if limit is not None and len(sent) >= limit:
                    break
                try:
                    host, port = self._parse_net_addr(addr, "udp")
                    if exclude_addr and host == exclude_addr[0] and port == exclude_addr[1]:
                        continue
                except Exception:
                    continue
                if await self._send_udp_addr(addr, packet):
                    sent.add(addr)

    async def broadcast(self, packet: Dict[str, Any], exclude: Optional[Set[str]] = None) -> None:
        exclude = exclude or set()
        targets = [peer for pid, peer in list(self.peers.items()) if pid not in exclude]
        if targets:
            # Same rationale as relay_server: never let one slow peer stall
            # the whole fan-out.
            await asyncio.gather(*(peer.send(packet) for peer in targets), return_exceptions=True)

    async def send_to_peer(self, peer_id: str, packet: Dict[str, Any]) -> bool:
        if packet.get("protocol") == PROTOCOL_SERVER:
            action = packet.get("action")
            if action in srv_proto.ROOM_ENCRYPTED_ACTIONS:
                server_id = (packet.get("payload") or {}).get("server_id") or ""
                packet = self._seal_server_packet(str(server_id), packet)
            elif action == "join":
                peer = self.peers.get(peer_id)
                if peer is None or not peer.encrypted:
                    # The join carries the room key in the clear.  A relay or a
                    # plaintext link would expose it, so refuse instead of
                    # silently downgrading; the caller retries once the direct
                    # encrypted handshake completes.
                    logger.warning("Refusing to send a room key to %s without encryption", peer_id)
                    return False
        peer = self.peers.get(peer_id)
        if peer is not None and getattr(peer, "alive", True):
            return await peer.send(packet)
        # Not connected directly.  A relay that knows the person still reaches
        # them, which is what lets a member talk to a room host behind hard NAT
        # (and every client of a user-run server talk to every other).
        nid = self._nid_for_peer_id(peer_id)
        if nid:
            return await self.send_via_relay(nid, packet)
        return False

    def _nid_for_peer_id(self, peer_id: str) -> str:
        """The Fi.nID behind a peer id, from the records gossiped to us."""
        if not peer_id:
            return ""
        for profiles in self.server_member_profiles.values():
            profile = profiles.get(peer_id)
            if profile and profile.get("nid"):
                return str(profile["nid"])
        for _key, value in self.dht.scan_prefix("/finet/nid/"):
            if value.get("peer_id") == peer_id:
                nid = (value.get("profile") or {}).get("nid")
                if nid:
                    return str(nid)
        return ""

    async def _deliver_via_record(self, rec: Dict[str, Any], packet: Dict[str, Any]) -> bool:
        if not rec:
            return False
        pid = rec.get("peer_id")
        if pid and pid in self.peers:
            return await self.peers[pid].send(packet)
        own = self._own_endpoints()
        for addr in rec.get("addrs") or []:
            try:
                host, port = self._parse_tcp_addr(addr)
            except Exception:
                continue
            # A record lists loopback and LAN addresses too.  With the same
            # port as ours they lead back to this very process, and a dial to
            # ourselves costs a full handshake timeout per send.
            if (host, port) in own:
                continue
            try:
                conn = await self.dial(host, port)
            except Exception:
                conn = None
            if conn is None:
                continue
            if pid and conn.peer_id != pid:
                # Somebody else answers on that address — a stale record, or a
                # different Fi.Net instance on this machine's loopback.
                continue
            return await conn.send(packet)
        for addr in rec.get("udp_addrs") or []:
            if await self._send_udp_addr(addr, packet):
                return True
        return False

    async def send_to_nid(self, nid: str, packet: Dict[str, Any]) -> bool:
        if self.transport_mode == TRANSPORT_SERVER and not self.dedicated:
            return await self._send_via_own_server(nid, packet)
        # Prefer the active Fi.Connections network so all modules route through it.
        if self.active_network_id:
            scoped = self.dht.get(self._net_member_key(self.active_network_id, nid))
            if await self._deliver_via_record(scoped, packet):
                return True
        rec = self.dht.get_nid(nid)
        if await self._deliver_via_record(rec, packet):
            return True
        # Fallback: search connected peers by profile nid
        for peer in self.peers.values():
            if (peer.profile or {}).get("nid") == nid:
                return await peer.send(packet)
        # A brand-new node has nobody to gossip *to* us, so the record above
        # may simply not exist yet: ask the worldwide DHT where this person
        # lives and dial them.  A recent miss is not retried on every send.
        last_miss = self._nid_resolve_misses.get(nid, 0.0)
        if time.monotonic() - last_miss > self.NID_RESOLVE_MISS_COOLDOWN:
            rec = await self.resolve_nid(nid, timeout=self.NID_RESOLVE_TIMEOUT)
            if rec:
                if await self._deliver_via_record(rec, packet):
                    return True
                for peer in self.peers.values():
                    if (peer.profile or {}).get("nid") == nid:
                        return await peer.send(packet)
            else:
                self._nid_resolve_misses[nid] = time.monotonic()
        # Last resort: neither of us may be dialable — a hard-NAT user on a 4G
        # link cannot accept an inbound connection at all, so without this the
        # message is simply lost.
        return await self.send_via_relay(nid, packet)

    async def send_to_linklocal(self, linklocal: str, packet: Dict[str, Any]) -> bool:
        if self._lan:
            peer = self._lan.find_linklocal(linklocal)
            if peer:
                conn = await self.dial(peer["host"], peer["port"])
                if conn:
                    return await conn.send(packet)
        for p in self.peers.values():
            if (p.profile or {}).get("linklocal") == linklocal:
                return await p.send(packet)
        return False

    def find_peer_by_nid(self, nid: str) -> Optional[Dict]:
        rec = self.dht.get_nid(nid)
        if rec:
            return rec
        for p in self.peers.values():
            if (p.profile or {}).get("nid") == nid:
                return {"peer_id": p.peer_id, "profile": p.profile, "addrs": []}
        return None

    #: Default patience for a worldwide nid lookup (DHT sweep + dial + gossip).
    NID_RESOLVE_TIMEOUT = 20.0
    #: After a failed lookup, send_to_nid skips re-resolving this nid for a
    #: while: a message to an offline friend must not stall 20 s every send.
    NID_RESOLVE_MISS_COOLDOWN = 30.0

    async def resolve_nid(self, nid: str, timeout: Optional[float] = None) -> Optional[Dict]:
        """Find a stranger anywhere in the world through the Mainline DHT.

        Every node in dht mode announces its own ``nid_infohash(nid)`` with a
        dialable port, so registering the same key in lookup-only mode (port
        0) makes the rendezvous report exactly the endpoints where that person
        lives.  The rendezvous callback dials them, and the handshake gossip
        carries the ``/finet/nid/<nid>`` record back to us — after which
        ordinary routing takes over.  This is what closes the gap the local
        ``find_peer_by_nid`` cannot: a record only exists once somebody has
        gossiped it, which a brand-new node has nobody to.
        """
        nid = (nid or "").strip()
        if not nid or nid == self.account.nid:
            return None
        rec = self.find_peer_by_nid(nid)
        if rec:
            return rec
        rendezvous = self._rendezvous
        if rendezvous is None or not self._running:
            return None
        key = nid_infohash(nid)
        deadline = time.monotonic() + (
            timeout if timeout is not None else self.NID_RESOLVE_TIMEOUT
        )
        try:
            rendezvous.register(key, 0)
            # A key registered by an earlier lookup is not "new", so it would
            # not be due: force a sweep to start now rather than next tick.
            rendezvous.force_lookup()
            while time.monotonic() < deadline and self._running:
                rec = self.find_peer_by_nid(nid)
                if rec:
                    return rec
                await asyncio.sleep(0.5)
            return None
        except Exception:
            logger.debug("worldwide nid lookup failed for %s", nid, exc_info=True)
            return None
        finally:
            try:
                rendezvous.unregister(key)
            except Exception:
                pass

    def list_lan_peers(self) -> List[Dict]:
        if self._lan:
            try:
                return self._lan.list_peers()
            except Exception:
                return list(self._lan.peers.values())
        return []

    def list_connected(self) -> List[Dict]:
        out = []
        for p in self.peers.values():
            out.append(
                {
                    "peer_id": p.peer_id,
                    "profile": p.profile,
                    "nid": (p.profile or {}).get("nid", ""),
                    "name": (p.profile or {}).get("name", p.peer_id),
                    "linklocal": (p.profile or {}).get("linklocal", ""),
                }
            )
        return out

    def _bayevery_presence_payload(self, include_media: bool = False) -> Dict[str, Any]:
        """Presence for the public square, with an explicit media switch.

        The 30-second presence beat is broadcast over UDP as well as TCP, so it
        carries no pictures; a start-up or profile-change announcement asks for
        them and is large but rare.
        """
        profile = self.profile()
        payload = {
            "msg_id": f"presence-{self.peer_id}-{uuid.uuid4().hex[:12]}",
            "kind": "presence",
            "sender_nid": self.account.nid,
            "sender_snpid": self.account.snpid,
            "display": self.account.name,
            "color": self.account.color,
            "n_font": self.account.n_font,
            "m_font": self.account.m_font,
            "status": self.account.status,
            "description": self.account.description,
            "gender": profile.get("gender", "none"),
            "mood_color": profile.get("mood_color", ""),
            "mood_label": profile.get("mood_label", ""),
            "ts": time.time(),
        }
        if include_media:
            media = self.profile(include_media=True)
            payload["avatar"] = media.get("avatar", "")
            payload["banner"] = media.get("banner", "")
            # Without this the public-square profile card had no games while
            # the same card opened from a chat or a room did.
            payload["favorite_games"] = media.get("favorite_games", [])
        return payload

    async def publish_bayevery(self, text: str, attachment: Optional[Dict] = None) -> Dict[str, Any]:
        from finet.core.config import BAYEVERY_MAX_ATTACHMENT_BYTES, BAYEVERY_MAX_CHARS

        if not isinstance(text, str) or len(text) > BAYEVERY_MAX_CHARS:
            raise ValueError("BayEvery message exceeds character limit")
        if attachment:
            if not isinstance(attachment, dict) or int(attachment.get("size", 0) or 0) > BAYEVERY_MAX_ATTACHMENT_BYTES:
                raise ValueError("BayEvery attachment exceeds size limit")
        payload = {
            "msg_id": str(uuid.uuid4()),
            "kind": "chat",
            "sender_nid": self.account.nid,
            "sender_snpid": self.account.snpid,
            "display": self.account.name,
            "color": self.account.color,
            "n_font": self.account.n_font,
            "m_font": self.account.m_font,
            "status": self.account.status,
            "description": self.account.description,
            "gender": self.account.public_profile().get("gender", "none"),
            "mood_color": self.account.mood_color,
            "mood_label": self.account.mood_label,
            "text": text,
            "attachment": attachment,
            "ts": time.time(),
        }
        env = self.gossip.make_envelope(MESH_TOPIC_BAYEVERY, payload, self.peer_id)
        # A receiver drops an envelope above GOSSIP_MAX_BYTES, so an oversized
        # attachment was accepted here and silently never arrived.  Refuse it
        # at the publisher instead of losing it somewhere in the mesh.
        if self._byte_size(env, self.GOSSIP_MAX_BYTES) > self.GOSSIP_MAX_BYTES:
            raise ValueError("BayEvery packet exceeds the gossip size limit")
        # The UI displays its outgoing message itself.  Remember it here so a
        # mesh echo is not dispatched as a second incoming message.
        self.gossip.remember(env["msg_id"])
        self._cache_gossip(env)
        # Don't ingest locally to avoid duplication - let UI handle display
        packet = {"action": "gossip", "protocol": "finet/gossip", "payload": env}
        await self.broadcast(packet)
        await self._broadcast_udp_known(packet)
        return env

    def register_hosted_server(self, server: Dict[str, Any]) -> None:
        sid = server["id"]
        if server.get("field"):
            server["config"] = srv_proto.ensure_field_channels(
                server.get("config") or {}
            )
        current = self.dht.get_nid(self.account.nid) or {}
        public_ip = str(self.stun_mapping.get("address") or current.get("public_ip") or server.get("public_ip") or "")
        lan_ipv4 = self._local_ipv4()
        ipv4 = public_ip if public_ip and not public_ip.startswith("127.") else lan_ipv4
        server["port"] = self.port
        server["ipv4"] = ipv4
        server["lan_ipv4"] = lan_ipv4
        server["public_ip"] = public_ip
        server["stun"] = self.stun_mapping
        server["ipv6"] = self._local_ipv6()
        server["join_code"] = srv_proto.make_join_code(
            sid,
            self.peer_id,
            server.get("room_key", ""),
            server.get("ipv6", ""),
            server.get("ipv4", ""),
            self.announced_port(),
        )
        if self._rendezvous:
            try:
                self._rendezvous.register(server_infohash(sid), self.announced_port())
            except Exception as exc:
                logger.warning("server rendezvous registration failed: %s", exc)
        self.hosted_servers[sid] = server
        self.remember_server_room_key(sid, str(server.get("room_key") or ""))
        self.server_members[sid] = set()
        self.server_member_profiles[sid] = {
            self.peer_id: dict(self.profile()),
        }
        self.dht.put_server(
            sid,
            {
                "host_peer": self.peer_id,
                "name": server.get("name"),
                "admin_nid": self.account.nid,
                # What a joiner has to dial, which is the mapped port when the
                # router picked a different one.
                "port": self.announced_port(),
                # Deliberately no join_code: it embeds the room key, and
                # anything in the DHT is readable by every node that gossips.
                "addrs": self._advertised_addresses(public_ip),
                "udp_addrs": self._advertised_udp_addresses(),
                "stun": self.stun_mapping,
            },
        )

    def _members_payload(self, server_id: str) -> Dict[str, Dict[str, Any]]:
        members = dict(self.server_member_profiles.get(server_id, {}))
        # Room snapshots travel over the members' TCP links, so they can carry
        # the pictures; without them an avatar clicked in a room had nothing to
        # show.
        members[self.peer_id] = dict(self.profile(include_media=True))
        return members

    async def _broadcast_member_snapshot(self, server_id: str) -> None:
        if server_id not in self.hosted_servers:
            return
        pkt = {
            "action": "members",
            "protocol": PROTOCOL_SERVER,
            "payload": {
                "server_id": server_id,
                "members": self._members_payload(server_id),
            },
        }
        await self.relay_server(server_id, pkt)
        if self.on_packet:
            self.on_packet(self.peer_id, pkt)

    # ── screen sharing (host side) ───────────────────────────────────────────
    def screen_shares(self, server_id: str) -> List[Dict[str, Any]]:
        """Live screen shares in a room this node hosts."""
        try:
            return self._screen_relay.shares(server_id)
        except Exception as exc:
            logger.debug("Screen share snapshot failed: %s", exc)
            return []

    async def start_local_screen_share(
        self,
        server_id: str,
        video_track,
        audio_tracks: Optional[List[Any]] = None,
        audio_labels: Optional[List[str]] = None,
        fps: int = 0,
        kind: str = "screen",
    ) -> Dict[str, Any]:
        """Publish this machine's own screen from a room it hosts.

        No WebRTC hop to itself: the local tracks go straight into the relay.
        The host's share therefore cannot fail on NAT, which matters because
        the host is the machine everybody else depends on.
        """
        if server_id not in self.hosted_servers:
            return {}
        return await self._screen_relay.start_local_share(
            server_id,
            self.account.nid,
            self.account.name,
            self.account.snpid,
            list(audio_labels or []),
            int(fps or 0),
            video_track,
            list(audio_tracks or []),
            kind=kind,
        )

    async def stop_local_screen_share(self, server_id: str) -> None:
        await self._screen_relay.stop_local_share(server_id, self.account.nid)

    async def set_screen_blocked(self, server_id: str, blocked: List[str]) -> None:
        """Set who may not draw on this host's own broadcast."""
        await self._screen_relay.set_blocked_local(server_id, list(blocked or []))

    async def _remove_peer_from_servers(self, conn: PeerConnection) -> None:
        removed_from: List[str] = []
        for server_id, members in self.server_members.items():
            if conn.peer_id in members:
                members.discard(conn.peer_id)
                self.server_member_profiles.setdefault(server_id, {}).pop(conn.peer_id, None)
                removed_from.append(server_id)
        for server_id in removed_from:
            profile = conn.profile or {}
            nid = profile.get("nid", "")
            if nid:
                self.hosted_servers.get(server_id, {}).setdefault("voice_members", {}).pop(nid, None)
                await self.relay_server(
                    server_id,
                    srv_proto.make_server_packet(
                        "voice", {"server_id": server_id, "sub": "leave", "nid": nid}
                    ),
                )
                # A member who left cannot keep broadcasting, and cannot keep
                # watching: both of their sessions belong to a peer that is
                # gone, and leaving them registered would show a thumbnail for
                # a share nobody can serve.
                try:
                    await self._screen_relay.drop_member(server_id, nid)
                except Exception as exc:
                    logger.debug("Screen cleanup for %s failed: %s", nid, exc)
            await self._broadcast_member_snapshot(server_id)
            name = (conn.profile or {}).get("name") or "peer"
            srv = self.hosted_servers.get(server_id) or {}
            if srv.get("field"):
                people = self._room_people(server_id)
                notice = {
                    "key": "notice_actions_leave",
                    "args": {
                        "name": name,
                        "total": len(people),
                        "names": srv_proto.compact_names(list(people.values())),
                    },
                }
            else:
                notice = {"key": "notice_member_left", "args": {"name": name}}
            await self._announce_room(server_id, notice)

    async def connect_to_peer(self, host: str, port: int) -> bool:
        """Подключиться к пиру по адресу host:port"""
        try:
            conn = await self.dial(host, port)
            return conn is not None
        except Exception as e:
            logger.warning("Failed to connect to %s:%s: %s", host, port, e)
            return False

    def generate_invite_code(self) -> str:
        """Генерировать invite code для текущего узла"""
        import socket
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                local_ip = s.getsockname()[0]
        except Exception:
            local_ip = "127.0.0.1"
        
        raw = f"{self.peer_id}|{local_ip}|{self.port}|{int(time.time())}"
        encoded = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
        return f"FINETINVITE|{encoded}"

    @staticmethod
    def parse_invite_code(code: str) -> tuple[str, str, int]:
        """Распарсить invite code. Возвращает (peer_id, ip, port)"""
        if not code.startswith("FINETINVITE|"):
            raise ValueError("Invalid invite code format")
        
        code = code[12:]  # Remove "FINETINVITE|"
        pad = "=" * (-len(code) % 4)
        try:
            raw = base64.urlsafe_b64decode(code + pad).decode()
            parts = raw.split("|")
            if len(parts) < 3:
                raise ValueError("Invalid invite code content")
            peer_id = parts[0]
            ip = parts[1]
            port = int(parts[2])
            return peer_id, ip, port
        except Exception as e:
            raise ValueError(f"Failed to parse invite code: {e}")

    # ── Fi.Connections overlay networks ──────────────────────────────────────
    @staticmethod
    def _net_meta_key(net_id: str) -> str:
        return f"/finet/net/{net_id}"

    @staticmethod
    def _net_member_key(net_id: str, nid: str) -> str:
        return f"/finet/net/{net_id}/{nid}"

    def _ensure_network(self, net_id: str, name: str = "", owner_nid: str = "") -> Dict[str, Any]:
        """Create or update the local view of a network.

        ``owner_nid`` is *not* defaulted to this account: joining an existing
        network used to make the joiner its owner locally, and the next announce
        published that lie to everyone.  Only :meth:`create_network` passes the
        creator explicitly; a joiner passes the owner read from the gossiped
        meta record, or an empty string while it is still unknown.
        """
        net = self.networks.get(net_id)
        if net is None:
            net = {
                "id": net_id,
                "name": name or net_id[:16],
                "owner_nid": owner_nid,
                "created": int(time.time()),
                "members": set(),
            }
            self.networks[net_id] = net
        else:
            if name:
                net["name"] = name
            if owner_nid:
                net["owner_nid"] = owner_nid
        return net

    def _sync_network_meta(self, net_id: str) -> Dict[str, Any]:
        """Adopt the gossiped name/owner of a network into the local view.

        The meta record was written but never read back, so a member kept the
        name and owner it had at join time and could republish a stale owner.
        """
        net = self.networks.get(net_id)
        if not net:
            return {}
        meta = self.dht.get(self._net_meta_key(net_id)) or {}
        if not isinstance(meta, dict):
            return {}
        owner = str(meta.get("owner_nid") or "")
        name = str(meta.get("name") or "")
        if owner:
            net["owner_nid"] = owner
        if name:
            net["name"] = name
        if meta.get("created") and not net.get("created"):
            net["created"] = meta.get("created")
        return meta

    def create_network(self, name: str = "") -> Dict[str, Any]:
        net_id = "FNC-" + uuid.uuid4().hex[:16].upper()
        net = self._ensure_network(net_id, name or "My Network", self.account.nid)
        self._register_network(net_id)
        self._announce_network(net_id)
        logger.info("Created Fi.Connections network %s (%s)", net_id, net["name"])
        return self._network_public(net)

    def join_network(self, net_id: str, name: str = "") -> Optional[Dict[str, Any]]:
        net_id = (net_id or "").strip()
        if not net_id:
            return None
        # The network already exists on its creator's node and, if any gossip
        # reached us, in our store.  Taking its real name and owner from there
        # is what keeps a joiner from showing up as the owner.
        meta = self.dht.get(self._net_meta_key(net_id)) or {}
        if not isinstance(meta, dict):
            meta = {}
        net = self._ensure_network(
            net_id,
            name or str(meta.get("name") or ""),
            str(meta.get("owner_nid") or ""),
        )
        self._register_network(net_id)
        self._announce_network(net_id)
        # Connect to the members we can already see instead of waiting for the
        # periodic mesh pass; joining an overlay should show people promptly.
        try:
            self._spawn_bg(self._dial_network_members(limit=8))
        except RuntimeError:
            pass
        logger.info("Joined Fi.Connections network %s", net_id)
        return self._network_public(net)

    def leave_network(self, net_id: str) -> None:
        net = self.networks.pop(net_id, None)
        if not net:
            return
        infohash = network_infohash(net_id)
        if self._rendezvous:
            try:
                self._rendezvous.unregister(infohash)
            except Exception:
                pass
        self.dht.delete(self._net_member_key(net_id, self.account.nid))
        if self.active_network_id == net_id:
            self.active_network_id = None

    def set_active_network(self, net_id: Optional[str]) -> None:
        if net_id and net_id not in self.networks:
            return
        self.active_network_id = net_id or None

    def rename_network(self, net_id: str, name: str) -> None:
        net = self.networks.get(net_id)
        if net and name:
            net["name"] = name
            self._announce_network(net_id)

    def transfer_network(self, net_id: str, target_nid: str) -> bool:
        net = self.networks.get(net_id)
        if not net or net.get("owner_nid") != self.account.nid:
            return False
        target_nid = (target_nid or "").strip()
        if not target_nid or target_nid == self.account.nid:
            return False
        net["owner_nid"] = target_nid
        # Write the meta record first.  _announce_network treats an existing
        # meta owner as authoritative (that is what stops a stale member from
        # rolling a transfer back), so the new owner must already be in it.
        self.dht.put(
            self._net_meta_key(net_id),
            {
                "name": net.get("name", net_id[:16]),
                "owner_nid": target_nid,
                "created": net.get("created"),
            },
        )
        self._announce_network(net_id)
        logger.info("Transferred ownership of %s to %s", net_id, target_nid[:12])
        return True

    def list_networks(self) -> List[Dict[str, Any]]:
        return [self._network_public(net) for net in self.networks.values()]

    def _network_public(self, net: Dict[str, Any]) -> Dict[str, Any]:
        net_id = net["id"]
        self._sync_network_meta(net_id)
        return {
            "id": net_id,
            "name": net.get("name", net_id[:16]),
            "owner_nid": net.get("owner_nid", ""),
            "created": net.get("created"),
            "active": self.active_network_id == net_id,
            "members": self.network_peers(net_id),
        }

    #: How long a rendezvous sighting keeps a member visible in the roster.
    NET_SEEN_TTL = 600.0
    #: A member record whose ``last_seen`` is further in the future than this
    #: is treated as bogus.  Small clock differences between machines are
    #: normal; an attacker-supplied "year 2100" record would otherwise stay
    #: fresh forever and never leave the roster.
    MEMBER_CLOCK_SKEW = 300.0

    def _member_record_fresh(self, value: Dict[str, Any], now_wall: float) -> bool:
        """Whether a gossiped member record is recent enough to show.

        The DHT entry lives for an hour, so without this check a member who
        left hours ago stayed in the roster — the "ghosts from other accounts"
        report.  Every running node refreshes its own record every heartbeat.
        """
        try:
            seen_at = float(value.get("last_seen") or 0)
        except (TypeError, ValueError):
            return False
        if seen_at <= 0:
            return False
        if seen_at > now_wall + self.MEMBER_CLOCK_SKEW:
            return False
        return now_wall - seen_at <= self.NET_SEEN_TTL

    def _conn_endpoint(self, conn: "PeerConnection") -> Optional[Tuple[str, int]]:
        try:
            addr = conn.writer.get_extra_info("peername")
        except Exception:
            addr = None
        if isinstance(addr, tuple) and len(addr) >= 2:
            try:
                return (str(addr[0]), int(addr[1]))
            except (TypeError, ValueError):
                return None
        return None

    def _peer_endpoints(self, peer: "PeerConnection") -> Set[Tuple[str, int]]:
        """Every endpoint a live peer may have been advertised at.

        An outbound socket's peername is the advertised address itself.  An
        inbound socket carries the caller's ephemeral source port, so the port
        from its hello (``listen_port``) is what matches the roster.
        """
        endpoints: Set[Tuple[str, int]] = set()
        addr = self._conn_endpoint(peer)
        if addr is None:
            return endpoints
        endpoints.add(addr)
        listen_port = int(getattr(peer, "listen_port", 0) or 0)
        if listen_port:
            endpoints.add((addr[0], listen_port))
        return endpoints

    def _endpoint_connected(self, host: str, port: int) -> bool:
        for peer in self.peers.values():
            if getattr(peer, "alive", False) and (host, port) in self._peer_endpoints(peer):
                return True
        return False

    def network_peers(self, net_id: str) -> List[Dict[str, Any]]:
        self._sync_network_meta(net_id)
        owner_nid = (self.networks.get(net_id) or {}).get("owner_nid", "")
        prefix = f"/finet/net/{net_id}/"
        out: List[Dict[str, Any]] = []
        seen: Set[str] = set()
        now_wall = time.time()
        # A peer restarting gets a new peer_id; matching by nID keeps the
        # roster honest instead of showing a connected member as offline.
        live_by_nid = {
            nid: peer
            for peer in self.peers.values()
            if getattr(peer, "alive", False)
            for nid in ((peer.profile or {}).get("nid"),)
            if nid
        }
        for key, value in self.dht.scan_prefix(prefix):
            nid = key[len(prefix):]
            if not nid or nid in seen:
                continue
            is_self = nid == self.account.nid
            # The DHT keeps a record for an hour, so a member who stopped
            # announcing long ago must not stay in the roster as a ghost.
            if not is_self and not self._member_record_fresh(value, now_wall):
                continue
            seen.add(nid)
            profile = value.get("profile") or {}
            pid = value.get("peer_id")
            peer = None if is_self else (self.peers.get(pid) or live_by_nid.get(nid))
            out.append(
                {
                    "nid": nid,
                    "name": profile.get("name") or nid[:8],
                    "peer_id": self.peer_id if is_self else (pid or ""),
                    "online": True if is_self else bool(peer and getattr(peer, "alive", False)),
                    "owner": nid == owner_nid,
                    "self": is_self,
                    "encrypted": bool(peer and getattr(peer, "encrypted", False)),
                    "profile": profile,
                }
            )
        # A member found through the overlay's DHT infohash may be connected
        # before their membership record gossips to us.  Match the live link
        # against the endpoints that lookup returned so they appear anyway.
        now = time.monotonic()
        overlay = self._net_seen.get(net_id) or {}
        for endpoint, ts in list(overlay.items()):
            if now - ts > self.NET_SEEN_TTL:
                overlay.pop(endpoint, None)
        if overlay:
            overlay_set = set(overlay)
            for peer in self.peers.values():
                if not getattr(peer, "alive", False):
                    continue
                nid = (peer.profile or {}).get("nid") or ""
                if not nid or nid in seen:
                    continue
                if not (self._peer_endpoints(peer) & overlay_set):
                    continue
                seen.add(nid)
                profile = dict(peer.profile or {})
                out.append(
                    {
                        "nid": nid,
                        "name": profile.get("name") or nid[:8],
                        "peer_id": peer.peer_id,
                        "online": True,
                        "owner": nid == owner_nid,
                        "self": False,
                        "encrypted": bool(getattr(peer, "encrypted", False)),
                        "profile": profile,
                    }
                )
        if self.account.nid not in seen:
            out.append(
                {
                    "nid": self.account.nid,
                    "name": self.account.name,
                    "peer_id": self.peer_id,
                    "online": True,
                    "owner": self.account.nid == owner_nid,
                    "self": True,
                    "encrypted": False,
                    "profile": self.profile(),
                }
            )
        out.sort(key=lambda m: (not m.get("online"), str(m.get("name") or "").casefold()))
        return out

    async def _dial_network_members(self, limit: int = 8) -> int:
        """Dial overlay members that are not connected yet.

        Hamachi-style overlays are expected to bring their members together;
        waiting for a generic gossip sweep leaves a freshly joined network with
        an empty roster for minutes.  Both the periodic mesh loop and the UI
        Refresh button call this.
        """
        if not self.networks or not self._running:
            return 0
        own = self._own_endpoints()
        candidates: Dict[Tuple[str, int], float] = {}
        now = time.monotonic()
        now_wall = time.time()
        for net_id in list(self.networks.keys()):
            prefix = f"/finet/net/{net_id}/"
            for _key, value in self.dht.scan_prefix(prefix):
                # Never dial an address from a member who stopped announcing:
                # it is usually a recycled IP or a closed port.
                if not self._member_record_fresh(value, now_wall):
                    continue
                for addr in value.get("addrs") or []:
                    try:
                        host, port = self._parse_tcp_addr(addr)
                    except Exception:
                        continue
                    if not host or host in ("0.0.0.0", "::", "127.0.0.1"):
                        continue
                    if (host, port) in own:
                        continue
                    candidates[(host, port)] = now
            overlay = self._net_seen.get(net_id) or {}
            for endpoint, ts in list(overlay.items()):
                if now - ts <= self.NET_SEEN_TTL:
                    candidates[endpoint] = max(candidates.get(endpoint, 0.0), ts)
        tried = 0
        for (host, port), _ts in sorted(candidates.items(), key=lambda kv: kv[1], reverse=True):
            if tried >= limit:
                break
            if self._endpoint_connected(host, port):
                continue
            tried += 1
            self._spawn_bg(self._safe_dial(host, port))
        return tried

    async def refresh_discovery(self) -> Dict[str, Any]:
        """Run every discovery path now instead of waiting for its timer.

        The DHT sweep is periodic and dials are de-duplicated, so a node that
        just started — or one whose link dropped — can look empty for minutes
        even though the network is healthy.  The Refresh button calls this.
        """
        public_ip = str(self.stun_mapping.get("address") or "")
        self.dht.put_nid(
            self.account.nid,
            {
                "peer_id": self.peer_id,
                "addrs": self._advertised_addresses(public_ip),
                "public_ip": public_ip,
                "stun": self.stun_mapping,
                "udp_addrs": self._advertised_udp_addresses(),
                "profile": self.profile(),
                "last_seen": time.time(),
            },
        )
        announced = 0
        if self.networks:
            try:
                self._announce_all_networks()
                announced = len(self.networks)
            except Exception:
                logger.debug("refresh announce failed", exc_info=True)
            for net_id in list(self.networks.keys()):
                self._register_network(net_id)
        rendezvous_forced = False
        if self._rendezvous is not None:
            try:
                self._rendezvous.force_lookup()
                rendezvous_forced = True
            except Exception:
                logger.debug("refresh rendezvous failed", exc_info=True)
        # A hello round makes every live peer send back its gossip table, so
        # the roster and t2t records update in one round instead of five seconds.
        hello = {
            "action": "hello",
            "protocol": "finet/control",
            "payload": {
                "profile": self.profile(),
                "peer_id": self.peer_id,
                "port": self.announced_port(),
                "transport_mode": self.transport_mode,
                "reachable": self.is_reachable(),
                "relay_nid": self.relay_nid,
                "dht": self.dht.dump_for_gossip(120, self._gossip_priority()),
            },
        }
        try:
            await self.broadcast(hello)
        except Exception:
            logger.debug("refresh hello broadcast failed", exc_info=True)
        member_dials = await self._dial_network_members(limit=16)
        mesh_dials = 0
        for host, port in list(self._recent_dht_peers.keys())[:8]:
            self._spawn_bg(self._safe_dial(host, port))
            mesh_dials += 1
        logger.info(
            "Manual discovery refresh: %d overlay(s), rendezvous=%s, %d member dial(s), %d mesh dial(s)",
            announced,
            "yes" if rendezvous_forced else "no",
            member_dials,
            mesh_dials,
        )
        return {
            "networks": announced,
            "rendezvous": rendezvous_forced,
            "member_dials": member_dials,
            "mesh_dials": mesh_dials,
            "peers": len(self.peers),
        }


    async def announce_profile_changed(self) -> None:
        """Publish an edited profile right now.

        The five-second hello and the thirty-second presence beats used to be
        the only carriers, which is why a saved status appeared to change after
        a few seconds.  This sends a rich hello to every TCP peer, one rich
        BayEvery presence and fresh member snapshots for hosted rooms, so the
        edit lands everywhere in one round trip.
        """
        if not self._running:
            return
        hello = self._hello()
        try:
            await self.broadcast(hello)
        except Exception:
            logger.debug("profile hello broadcast failed", exc_info=True)
        env = self.gossip.make_envelope(
            MESH_TOPIC_BAYEVERY,
            self._bayevery_presence_payload(include_media=True),
            self.peer_id,
        )
        self.gossip.remember(env["msg_id"])
        self._cache_gossip(env)
        packet = {"action": "gossip", "protocol": "finet/gossip", "payload": env}
        try:
            await self.broadcast(packet)
            await self._broadcast_udp_known(packet)
        except Exception:
            logger.debug("profile presence broadcast failed", exc_info=True)
        for server_id in list(self.hosted_servers):
            try:
                await self._broadcast_member_snapshot(server_id)
            except Exception:
                logger.debug("profile member snapshot failed", exc_info=True)
        # Keep the DHT card current too: a lookup by nID must not return the
        # previous status just because the heartbeat has not run yet.
        record = dict(self.dht.get_nid(self.account.nid) or {})
        if record:
            record["profile"] = self.profile()
            record["last_seen"] = time.time()
            self.dht.put_nid(self.account.nid, record)
        # Fi.Connections rosters read the per-network member records, not the
        # nID card; refresh those too so the new status shows up there at once.
        self._announce_all_networks()

    def _register_network(self, net_id: str) -> None:
        """Start announcing/looking up a network, and search for it right away.

        Registering alone used to leave the user staring at an empty member
        list until the rendezvous loop happened to reach this key, which could
        take minutes.  A new key is now due immediately and the loop is woken,
        so members appear within seconds of joining.
        """
        infohash = network_infohash(net_id)
        if self._rendezvous:
            try:
                # Announce the port a stranger must dial, not the bound one —
                # with a NAT mapping the bound port is unreachable from outside
                # and every lookup would return dead endpoints.
                self._rendezvous.register(infohash, self.announced_port())
                self._rendezvous.force_lookup()
            except Exception as exc:
                logger.warning("Fi.Connections network registration failed: %s", exc)

    def _announce_network(self, net_id: str) -> None:
        net = self.networks.get(net_id)
        if not net:
            return
        public_ip = str(self.stun_mapping.get("address") or "")
        # A gossiped meta owner beats the local guess.  Otherwise a member who
        # joined while the meta was still unknown (or an old owner after a
        # transfer) would publish their own stale owner and overwrite the truth.
        meta = self.dht.get(self._net_meta_key(net_id)) or {}
        if not isinstance(meta, dict):
            meta = {}
        existing_owner = str(meta.get("owner_nid") or "")
        owner = existing_owner or str(net.get("owner_nid") or "")
        if existing_owner:
            net["owner_nid"] = existing_owner
        created = meta.get("created") or net.get("created")
        # Without an owner there is nothing true to publish; the member record
        # below is what makes us visible in the meantime.
        if owner:
            self.dht.put(
                self._net_meta_key(net_id),
                {
                    "name": net.get("name", net_id[:16]),
                    "owner_nid": owner,
                    "created": created,
                },
            )
        self.dht.put(
            self._net_member_key(net_id, self.account.nid),
            {
                "peer_id": self.peer_id,
                "addrs": self._advertised_addresses(public_ip),
                "udp_addrs": self._advertised_udp_addresses(),
                "profile": self.profile(),
                "last_seen": time.time(),
            },
        )
        net.setdefault("members", set()).add(self.account.nid)

    def _announce_all_networks(self) -> None:
        for net_id in list(self.networks.keys()):
            self._announce_network(net_id)

    # ── public servers scoped to a shared bootstrap node ─────────────────────
    #: A public-room record is refreshed every heartbeat.  One that stopped
    #: being refreshed is a room whose host is gone; the DHT's hour-long TTL
    #: would otherwise keep advertising it long after it closed.
    PUBLIC_SERVER_TTL = 900.0

    def announce_public_server(self, server: Dict[str, Any]) -> None:
        sid = server.get("id")
        if not sid:
            return
        self.dht.put(
            f"/finet/pub-srv/{sid}",
            {
                "server_id": sid,
                "name": server.get("name", sid[:8]),
                "host_peer": server.get("host_peer", self.peer_id),
                "host_nid": self.account.nid,
                # No join code here: it embeds the room key.  The listing only
                # says the room exists; the owner hands out the code directly.
                "invite_required": True,
                "host": server.get("ipv4", ""),
                "port": self.announced_port() if server.get("ipv4") == server.get("public_ip") and server.get("public_ip") else server.get("port", self.announced_port()),
                "bootstrap": self._bootstrap_fingerprint(),
                # Which discovery method(s) this room is reachable through,
                # so the client list can name the network instead of guessing.
                "network": server.get("network") or self.network_tokens(),
                "ts": time.time(),
            },
        )

    def list_public_servers(self) -> List[Dict[str, Any]]:
        mine = {a.strip() for a in (self.bootstrap or []) if a.strip()}
        now = time.time()
        out: List[Dict[str, Any]] = []
        for _key, value in self.dht.scan_prefix("/finet/pub-srv/"):
            if value.get("host_nid") == self.account.nid:
                continue
            try:
                ts = float(value.get("ts") or 0.0)
            except (TypeError, ValueError):
                continue
            # Same rule as the DHT merge: a record dated far into the future
            # would outrank every refresh forever and never expire.
            if ts <= 0 or ts > now + self.MEMBER_CLOCK_SKEW or now - ts > self.PUBLIC_SERVER_TTL:
                continue
            theirs = {a.strip() for a in (value.get("bootstrap") or "").split("|") if a.strip()}
            # An empty set means "the global network" (Mainline DHT or a mode
            # with no bootstrap configured).  The old rule required a non-empty
            # intersection, which hid every room whenever either side used the
            # default setup — the room was announced, gossiped, and then
            # filtered out on display.  Two *different* private bootstraps
            # still do not see each other.
            if not mine or not theirs or (mine & theirs):
                out.append(value)
        out.sort(key=lambda v: v.get("ts") or 0, reverse=True)
        return out

    async def refresh_public_servers(self) -> List[Dict[str, Any]]:
        """Re-query the network for joinable public servers, then list them.

        ``list_public_servers`` only reads what is already in the local store,
        so calling it again answers the same question with the same paper.  This
        does the three things that can actually change the answer: it republishes
        our own public rooms with a fresh timestamp, it wakes the bootstrap probe
        so a dropped or newly added address is dialled now (the handshake is what
        hands us that peer's records), and it broadcasts one hello round so our
        table reaches the group and their heartbeats bring theirs back.  It then
        waits briefly so the merged records are in the store when the caller reads
        the list.
        """
        try:
            self._announce_public_servers()
        except Exception:
            logger.debug("public server re-announce failed", exc_info=True)
        try:
            # Only the bootstrap group carries these records, so waking its probe
            # is what makes a server published seconds ago discoverable now.
            self._bootstrap_wake.set()
            await self.broadcast(self._hello())
        except Exception:
            logger.debug("public server refresh round failed", exc_info=True)
        await asyncio.sleep(self.PUBLIC_SERVERS_REFRESH_WAIT)
        return self.list_public_servers()

    def _announce_public_servers(self) -> None:
        # No bootstrap is required: the record travels with hello/gossip to
        # whoever this node is connected to, which is exactly the group that
        # should see it.  Gating on a configured bootstrap kept every public
        # room invisible in the default DHT mode and in server mode.
        for server in self.hosted_servers.values():
            if (server.get("config") or {}).get("public"):
                self.announce_public_server(server)

    # ── Fields: public rooms hosted by whoever is online ─────────────────────
    def _field_endpoint(self) -> tuple[str, int]:
        """What another member should dial to reach this node."""
        current = self.dht.get_nid(self.account.nid) or {}
        public_ip = str(self.stun_mapping.get("address") or current.get("public_ip") or "")
        host = public_ip or self._local_ipv4()
        return host, self.announced_port()

    def _field_creator_trusted(self, record: Dict[str, Any]) -> bool:
        """Signature, id binding and the nID pin, all at once.

        The signature alone cannot tell "the creator" from "somebody claiming
        the creator's nID": the record carries its own public key.  The pin
        learned from a signed hello is the missing link.
        """
        if not field_proto.verify_field(record):
            return False
        creator = record.get("creator") or {}
        nid = str(creator.get("nid") or "")
        pub = str(creator.get("sign_pub") or "")
        pinned = self._nid_sign_pins.get(nid)
        return not pinned or pinned == pub

    def join_field(self, record: Dict[str, Any], room_key: str) -> bool:
        """Start keeping this field alive while this node runs.

        Only a record whose creator signature checks out is accepted: the
        signature is what stops somebody from relisting a known field under a
        different key or with a different avatar.
        """
        if not isinstance(record, dict) or not self._field_creator_trusted(record):
            logger.warning("Refused a field with a bad creator signature")
            return False
        field_id = str(record.get("field_id") or "")
        if not field_id:
            return False
        self.joined_fields[field_id] = {
            "record": dict(record),
            "room_key": str(room_key or ""),
            "joined_ts": time.time(),
        }
        if room_key:
            self.remember_server_room_key(field_id, room_key)
        # Publish the heartbeat at once so the field is joinable without waiting
        # for the next five-second pass.
        try:
            self._announce_field(field_id)
        except Exception:
            logger.debug("field announce on join failed", exc_info=True)
        return True

    def leave_field(self, field_id: str) -> bool:
        field_id = str(field_id or "")
        entry = self.joined_fields.pop(field_id, None)
        if entry is None:
            return False
        # Removing our heartbeat record clears the local slot; a separate signed
        # tombstone propagates via gossip so remote peers evict us right away.
        try:
            self.dht.delete(field_proto.field_member_key(field_id, self.account.nid))
            tombstone = field_proto.make_member_record(
                self._sign_private,
                self._sign_public,
                field_id,
                self.account.nid,
                self.account.name,
                self.peer_id,
                "",
                0,
            )
            if tombstone:
                tombstone["left"] = True
                self.dht.put(
                    f"{field_proto.FIELD_PREFIX}{field_id}/left/{self.account.nid}",
                    tombstone,
                )
        except Exception:
            logger.debug("field heartbeat removal failed", exc_info=True)
        self._field_totals.pop(field_id, None)
        self.unhost_server(field_id)
        self._field_roles.pop(field_id, None)
        return True

    def unhost_server(self, server_id: str) -> None:
        """Stop relaying a room from this node.

        Used when a Field caretaker hands over: the room record and its history
        stay on disk with the member, but this node no longer answers joins.
        """
        sid = str(server_id or "")
        if sid not in self.hosted_servers:
            return
        self.hosted_servers.pop(sid, None)
        self.server_members.pop(sid, None)
        self.server_member_profiles.pop(sid, None)

    def _field_member_records(self, field_id: str, now: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
        """Verified member records of ``field_id``, newest heartbeat wins.

        A record is only trusted when the member signed it; otherwise a single
        peer could invent a roster and steer the election to itself.
        """
        now = time.time() if now is None else now
        out: Dict[str, Dict[str, Any]] = {}
        prefix = f"{field_proto.FIELD_PREFIX}{field_id}/m/"
        for _key, value in self.dht.scan_prefix(prefix):
            if not field_proto.verify_member_record(value):
                continue
            nid = str(value.get("nid") or "")
            if not nid:
                continue
            # A hello pins a nID to its signing key.  A heartbeat claiming a
            # known member with a different key is an impersonation attempt,
            # and the pin is the only thing that can catch it.
            pinned = self._nid_sign_pins.get(nid)
            if pinned and pinned != str(value.get("sign_pub") or ""):
                continue
            try:
                ts = float(value.get("ts") or 0.0)
            except (TypeError, ValueError):
                continue
            if ts <= 0 or ts > now + 300.0 or now - ts > field_proto.FIELD_TTL:
                continue
            current = out.get(nid)
            if current is None or ts >= float(current.get("ts") or 0.0):
                out[nid] = value
        # Drop any member whose newest signed record or leave tombstone is an exit.
        left_nids: List[str] = []
        left_prefix = f"{field_proto.FIELD_PREFIX}{field_id}/left/"
        for _key, value in self.dht.scan_prefix(left_prefix):
            if not field_proto.verify_member_record(value):
                continue
            nid = str(value.get("nid") or "")
            if not nid:
                continue
            pinned = self._nid_sign_pins.get(nid)
            if pinned and pinned != str(value.get("sign_pub") or ""):
                continue
            try:
                ts = float(value.get("ts") or 0.0)
            except (TypeError, ValueError):
                continue
            if ts <= 0 or ts > now + 300.0 or now - ts > field_proto.FIELD_TTL:
                continue
            current = out.get(nid)
            if current is not None and ts >= float(current.get("ts") or 0.0):
                left_nids.append(nid)
        for nid, rec in list(out.items()):
            if rec.get("left") or (not str(rec.get("host") or "") and int(rec.get("port") or 0) <= 0):
                if nid not in left_nids:
                    left_nids.append(nid)
        for nid in left_nids:
            out.pop(nid, None)
        if left_nids and field_id in self._field_totals:
            self._field_totals[field_id] = len(out)
        return out

    def _field_counts(self, field_id: str) -> tuple[int, int, Dict[str, Dict[str, Any]]]:
        now = time.time()
        records = self._field_member_records(field_id, now)
        online = {
            nid: rec
            for nid, rec in records.items()
            if now - float(rec.get("ts") or 0.0) <= field_proto.FIELD_ONLINE_TTL
        }
        total = len(records)
        # A field's membership never shrinks just because a heartbeat was late:
        # the listing would flicker between "12" and "2" all evening otherwise.
        total = max(total, int(self._field_totals.get(field_id) or 0))
        if total:
            self._field_totals[field_id] = total
        return len(online), total, online

    def _announce_field(self, field_id: str) -> None:
        entry = self.joined_fields.get(field_id)
        if entry is None:
            return
        host, port = self._field_endpoint()
        member = field_proto.make_member_record(
            self._sign_private,
            self._sign_public,
            field_id,
            self.account.nid,
            self.account.name,
            self.peer_id,
            host,
            port,
        )
        if member:
            self.dht.put(field_proto.field_member_key(field_id, self.account.nid), member)
        self._refresh_field_head(field_id, host, port)

    def _refresh_field_head(self, field_id: str, host: str, port: int) -> None:
        """Keep the discoverable head record current.

        Only the elected caretaker writes the live counters and its own
        endpoint; anybody else leaves the head record alone so two members
        cannot keep flipping the listing between them.
        """
        online, total, online_records = self._field_counts(field_id)
        caretaker_nid = field_proto.elect(online_records.keys(), self._field_creator_nid(field_id))
        if caretaker_nid != self.account.nid:
            return
        entry = self.joined_fields.get(field_id) or {}
        head = dict(entry.get("record") or {})
        if not head or not self._field_creator_trusted(head):
            return
        claim = field_proto.sign_claim(
            self._sign_private,
            self._sign_public,
            {
                "field_id": field_id,
                "nid": self.account.nid,
                "peer_id": self.peer_id,
                "host": host,
                "port": int(port),
                "ts": time.time(),
            },
        )
        if not claim:
            return
        head.update(
            {
                "caretaker": claim,
                "members_online": online,
                "members_total": total,
                "network": self.network_tokens(),
                "ts": time.time(),
            }
        )
        self.dht.put(field_proto.field_key(field_id), head)

    def _field_creator_nid(self, field_id: str) -> str:
        entry = self.joined_fields.get(field_id) or {}
        creator = str(((entry.get("record") or {}).get("creator") or {}).get("nid") or "")
        if creator:
            return creator
        head = self.dht.get(field_proto.field_key(field_id)) or {}
        return str((head.get("creator") or {}).get("nid") or "")

    def _field_role(self, field_id: str, caretaker_nid: str, creator_nid: str) -> str:
        """creator = owns the Field; caretaker = looks after it while they are away."""
        if field_id not in self.joined_fields:
            return ""
        if caretaker_nid != self.account.nid:
            return "member"
        return "creator" if creator_nid and creator_nid == self.account.nid else "caretaker"

    def _announce_fields(self) -> None:
        for field_id in list(self.joined_fields.keys()):
            try:
                self._announce_field(field_id)
            except Exception:
                logger.debug("field announce failed for %s", field_id, exc_info=True)

    def field_snapshot(self) -> List[Dict[str, Any]]:
        """Every field this node can see, with live counts and its caretaker."""
        out: List[Dict[str, Any]] = []
        for key, head in self.dht.scan_prefix(field_proto.FIELD_PREFIX):
            if not field_proto.is_head_key(key):
                continue
            if not self._field_creator_trusted(head):
                logger.debug("Ignored a field record with a bad signature: %s", key)
                continue
            field_id = str(head.get("field_id") or "")
            if not field_id or field_id != field_proto.field_id_from_key(key):
                continue
            online, total, online_records = self._field_counts(field_id)
            creator_nid = str((head.get("creator") or {}).get("nid") or "")
            caretaker_nid = field_proto.elect(online_records.keys(), creator_nid)
            record = field_proto.listing(head, online, total)
            caretaker = online_records.get(caretaker_nid) or {}
            # The endpoint comes from the *member heartbeat*, not from the head
            # record: the heartbeat is signed by the caretaker itself, so a
            # stale head cannot send joiners to the wrong machine.
            caretaker_name = str(caretaker.get("name") or "")
            if not caretaker_name and caretaker_nid and caretaker_nid == self.account.nid:
                caretaker_name = str(self.account.name or "")
            record["caretaker"] = {
                "nid": caretaker_nid,
                "peer_id": str(caretaker.get("peer_id") or ""),
                "host": str(caretaker.get("host") or ""),
                "port": int(caretaker.get("port") or 0),
                "caretaker_name": caretaker_name,
            }
            record["joined"] = field_id in self.joined_fields
            record["role"] = self._field_role(field_id, caretaker_nid, creator_nid)
            out.append(record)
        out.sort(key=lambda rec: (not rec.get("joined"), rec.get("name", "").casefold()))
        return out

    def field_roles(self) -> Dict[str, Dict[str, Any]]:
        """The role of this node in every joined field.

        Recomputed from the same election the listing uses, so the UI cannot
        end up promoting one machine while the others joined another.
        """
        roles: Dict[str, Dict[str, Any]] = {}
        for field_id in list(self.joined_fields.keys()):
            online, total, online_records = self._field_counts(field_id)
            creator_nid = self._field_creator_nid(field_id)
            caretaker_nid = field_proto.elect(online_records.keys(), creator_nid)
            caretaker = online_records.get(caretaker_nid) or {}
            caretaker_name = str(caretaker.get("name") or "")
            if not caretaker_name and caretaker_nid and caretaker_nid == self.account.nid:
                caretaker_name = str(self.account.name or "")
            roles[field_id] = {
                "field_id": field_id,
                "role": self._field_role(field_id, caretaker_nid, creator_nid),
                "caretaker_nid": caretaker_nid,
                "caretaker_peer": str(caretaker.get("peer_id") or ""),
                "caretaker_name": caretaker_name,
                "host": str(caretaker.get("host") or ""),
                "port": int(caretaker.get("port") or 0),
                "online": online,
                "total": total,
            }
        return roles

    async def _send_presence_loop(self, presence_env: Dict[str, Any]) -> None:
        """Send BayEvery presence periodically with fresh ids.

        The initial envelope is rich (it carries the avatar and banner); every
        repeat after it is rebuilt lean, so a picture is not re-broadcast every
        30 seconds.  Edits are announced separately by
        :meth:`announce_profile_changed`.
        """
        first = True
        while self._running:
            try:
                payload = dict(presence_env.get("payload") or {})
                payload.update(self._bayevery_presence_payload(include_media=first))
                if not first:
                    payload.pop("avatar", None)
                    payload.pop("banner", None)
                    payload.pop("favorite_games", None)
                first = False
                env = self.gossip.make_envelope(MESH_TOPIC_BAYEVERY, payload, self.peer_id)
                self.gossip.remember(env["msg_id"])
                self._cache_gossip(env)
                packet = {"action": "gossip", "protocol": "finet/gossip", "payload": env}
                await self.broadcast(packet)
                await self._broadcast_udp_known(packet)
            except Exception as e:
                logger.warning("Failed to send presence: %s", e)
            await asyncio.sleep(30)

    async def _get_public_ip(self) -> str:
        """Get public IP address for global connectivity."""
        try:
            # Try aiohttp first
            try:
                import aiohttp
                timeout = aiohttp.ClientTimeout(total=5.0)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get("https://api.ipify.org") as resp:
                        if resp.status == 200:
                            return (await resp.text()).strip()
            except Exception:
                pass
                
            # Fallback to socket-based approach
            import socket
            try:
                # Create a socket connection to a public DNS server
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.connect(("8.8.8.8", 80))
                    public_ip = s.getsockname()[0]
                
                # This might still be local, but it's our best effort
                if public_ip and not public_ip.startswith("127.") and not public_ip.startswith("192.168."):
                    return public_ip
            except Exception:
                pass
                
        except Exception as e:
            logger.warning("Failed to get public IP: %s", e)
        
        return "127.0.0.1"
