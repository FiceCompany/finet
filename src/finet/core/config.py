"""Core configuration and path helpers.

The application runs either from a source checkout or from a packaged
executable, and those two modes need *different* roots:

* **Bundle root** — the read-only payload shipped with the program (icons,
  default sounds, banword lists).  Inside a Nuitka/PyInstaller build this lives
  in the distribution directory (standalone) or in the temporary extraction
  directory (onefile), which must be derived from the executable — ``__file__``
  points into that temp dir and therefore cannot be trusted for resources.
* **Data root** — writable per-installation state (accounts, downloads, cache).
  This is the directory containing the executable, or the repository root when
  running from source.

Keeping the two separate is what makes a packaged build behave exactly like the
source checkout: accounts land in ``users/`` next to the exe, downloads in
``files/``, and nothing ever tries to write into the immutable bundle.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


def _is_frozen() -> bool:
    """True when running from a packaged executable (Nuitka or PyInstaller)."""
    return bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


def _compiled_info() -> object | None:
    """Return Nuitka's ``__compiled__`` namespace object, when present."""
    return globals().get("__compiled__")


def _exe_dir() -> Path:
    """Directory that contains the running executable."""
    exe = getattr(sys, "executable", "") or ""
    if exe:
        try:
            return Path(exe).resolve().parent
        except OSError:
            pass
    argv0 = sys.argv[0] if sys.argv else ""
    if argv0:
        try:
            return Path(argv0).resolve().parent
        except OSError:
            pass
    return Path.cwd()


def _source_root() -> Path:
    """Repository root when running from a source checkout."""
    package_root = Path(__file__).resolve().parents[2]
    return package_root.parent if package_root.name == "src" else package_root


def _bundle_dir() -> Path:
    """Directory holding the read-only bundled resources (``resources/``)."""
    override = os.environ.get("FINET_BUNDLE_DIR", "").strip()
    if override:
        try:
            candidate = Path(os.path.expanduser(override))
            if (candidate / "resources").is_dir():
                return candidate
        except (OSError, ValueError):
            pass

    if not _is_frozen():
        return _source_root()

    candidates: list[Path] = []
    compiled = _compiled_info()
    containing = getattr(compiled, "containing_dir", None) if compiled is not None else None
    if containing:
        candidates.append(Path(str(containing)))
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(str(meipass)))
    candidates.append(_exe_dir())

    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        # A sibling ``resources`` directory identifies the real bundle root.
        if (resolved / "resources").is_dir():
            return resolved
    return candidates[0] if candidates else Path.cwd()


def _is_writable(path: Path) -> bool:
    """True when ``path`` accepts writes (creating it first if necessary)."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".finet_write_test.{os.getpid()}.{os.urandom(4).hex()}"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


#: True when the executable's folder was not writable and per-user storage was
#: used instead (for example an installation under ``Program Files``).
DATA_ROOT_IS_FALLBACK = False


def _per_user_data_dir() -> Path | None:
    """Per-user writable data root used when the program folder is read-only."""
    appdata = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA")
    if appdata:
        return Path(appdata) / "Fi.Net"
    try:
        if sys.platform == "darwin":
            return Path.home() / "Library" / "Application Support" / "Fi.Net"
        if os.name == "posix":
            xdg = os.environ.get("XDG_DATA_HOME", "").strip()
            base = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".local" / "share"
            return base / "finet"
    except (OSError, RuntimeError):
        return None
    return None


def _data_root() -> Path:
    """Writable root: the folder holding the executable, or the repo root.

    A packaged build is meant to be portable — accounts and downloads live next
    to the exe.  When that folder is read-only (``Program Files``, ``/opt``,
    ``/Applications``, a network share, a locked USB stick) the per-user
    location is used instead, so the program still starts and saves state.
    """
    global DATA_ROOT_IS_FALLBACK

    override = os.environ.get("FINET_DATA_DIR", "").strip()
    if override:
        try:
            return Path(os.path.expanduser(override))
        except (OSError, ValueError):
            pass

    if not _is_frozen():
        return _source_root()

    exe_dir = _exe_dir()
    if _is_writable(exe_dir):
        return exe_dir

    fallback = _per_user_data_dir()
    if fallback is not None and _is_writable(fallback):
        DATA_ROOT_IS_FALLBACK = True
        return fallback
    return exe_dir


# Read-only payload shipped with the program.
BUNDLE_DIR = _bundle_dir()
# Writable per-installation state (accounts, downloads, cache, database).
DATA_ROOT = _data_root()

# ``PROJECT_ROOT``/``PACKAGE_ROOT`` are kept as aliases: they historically meant
# "the application root", which is now the writable data root.
PROJECT_ROOT = DATA_ROOT
PACKAGE_ROOT = DATA_ROOT

RESOURCES_DIR = BUNDLE_DIR / "resources"
ICONS_DIR = RESOURCES_DIR / "icons"

# Writable, seeded from the bundle on first run so users can add their own
# entries without ever touching the shipped files.
SOUNDS_DIR = DATA_ROOT / "sounds"
BANWORDS_DIR = DATA_ROOT / "banwords"
#: Icons the user imported in Settings.  The shipped catalogue stays read-only
#: in ``resources/icons``; a chosen picture is copied here as PNG.
APP_ICONS_DIR = DATA_ROOT / "icons"

USERS_DIR = DATA_ROOT / "users"
# Default location for received files; the account may override it (Settings).
DEFAULT_DOWNLOADS_DIRNAME = "files"
DOWNLOADS_DIR = DATA_ROOT / DEFAULT_DOWNLOADS_DIRNAME
TEMP_DIR = DATA_ROOT / "temp"
DATA_DIR = DATA_ROOT / "data"

AVAILABLE_FONTS = [
    "Century Gothic",
    "Courier New",
    "Consolas",
    "Times New Roman",
    "Comic Sans MS",
    "Arial",
    "Bahnschrift",
    "Verdana",
    "Microsoft YaHei",
]

THEMES = ("GrayClassic", "Toxic Green", "Darkness", "Sunshine", "Side Black", "Modern-like")
LANGUAGES = ("RU", "EN")

# Network
DEFAULT_TCP_PORT = 9400
DEFAULT_UDP_DISCOVERY_PORT = 9401
# asyncio StreamReader defaults to 64 KiB, which breaks BayEvery photos and
# 256 KiB t2t file chunks. Keep packets bounded but large enough for UI
# attachments that are intentionally sent inline.
MAX_PACKET_BYTES = 64 * 1024 * 1024
MDNS_SERVICE_TYPE = "_finet._udp.local."
# Hard cap on simultaneously tracked peers.  The mesh is fed by discovery and by
# inbound handshakes, so without a limit a flood of connections (each with a
# fresh peer id) would grow the peer table without bound.
MAX_PEERS = 256
MESH_TOPIC_BAYEVERY = "finet.bayevery.global"
PROTOCOL_T2T = "/finet/t2t/1.0.0"
PROTOCOL_SERVER = "/finet/server/1.0.0"
PROTOCOL_BOARD = "/finet/board/1.0.0"
PROTOCOL_SIGNALING = "/finet/signaling/1.0.0"
PROTOCOL_SYNC = "/finet/sync/1.0.0"

# Limits
BAYEVERY_MAX_CHARS = 250
BAYEVERY_SLOW_MODE_SEC = 5.0
# BayEvery is a gossip chat: every attachment is re-broadcast across the mesh,
# and a receiver ignores any envelope over GOSSIP_MAX_BYTES (2 MB).  1 MB of
# raw bytes becomes ~1.4 MB of base64, which fits that envelope with room for
# the profile fields -- and it is what the UI has always promised the user.
BAYEVERY_MAX_ATTACHMENT_BYTES = 1 * 1024 * 1024

T2T_ENET_MAX_PHOTO = 500 * 1024 * 1024
T2T_ENET_MAX_FILE = 10 * 1024 * 1024 * 1024
T2T_LOCAL_MAX_PHOTO = 750 * 1024 * 1024
T2T_LOCAL_MAX_FILE = 15 * 1024 * 1024 * 1024

SERVER_MAX_FILE_GB = 50
# Server chat attachments up to the administrator's limit ride a chunked
# transfer that the host passes through chunk by chunk.  Only small files go
# inline: a packet is one indivisible write, and a 25 MB one (≈45 MB on the
# wire after base64 and transport encryption) outlasts the read timeout on any
# slow uplink, which used to drop the sender out of the room mid-send.
SERVER_INLINE_ATTACHMENT_BYTES = 2 * 1024 * 1024
#: Largest inline attachment the host still accepts, for clients that predate
#: the smaller threshold above.
SERVER_INLINE_ACCEPT_BYTES = 25 * 1024 * 1024
#: Chunk size for the chunked server-transfer protocol.  1 MiB keeps every
#: packet under ~2 MB on the wire, so a slow link never trips a timeout.
SERVER_CHUNK_BYTES = 1024 * 1024
#: Bounds for the ``chunk_size`` a sender declares; receivers place chunks at
#: ``index * chunk_size``, so the value is validated rather than trusted.
SERVER_CHUNK_MIN_BYTES = 64 * 1024
SERVER_CHUNK_LIMIT_BYTES = 8 * 1024 * 1024
#: Base64 attachment bytes a room's history keeps for members who join later.
#: The history is sent in one ``join_ok`` packet, so it has to stay far below
#: MAX_PACKET_BYTES; older attachments keep their name and size only.
SERVER_HISTORY_ATTACHMENT_BUDGET = 16 * 1024 * 1024
#: When the admin leaves the size limit at 0 ("unlimited"), this is the hard
#: ceiling applied server-side so a single attachment cannot starve the host.
SERVER_CHUNK_MAX_BYTES = SERVER_MAX_FILE_GB * 1024 * 1024 * 1024

# (A separate `SERVER_INLINE_VIDEO_BYTES` used to live here.  Videos now travel
# the same inline-or-chunked path as every other attachment, so the constant had
# no readers left and was removed rather than left to imply a limit that no
# longer exists.)
#: Ceilings for the administrator's "max video size" / "max video length" fields.
SERVER_MAX_VIDEO_MB = 1024
SERVER_MAX_VIDEO_SECONDS = 3600

# Identity
NID_HEX_LEN = 87
LINKLOCAL_LEN = 16
PBKDF2_ITERATIONS = 200_000

# Bootstrap peers (multiaddr-like strings; empty = local-only until configured)
BOOTSTRAP_PEERS: list[str] = [
    # Users can add peers in Settings; defaults are empty for offline-first demo
]

# ── worldwide discovery ──────────────────────────────────────────────────────
#: How a node finds other Fi.Net nodes on the internet.  Bootstrap nodes and
#: Fi.Connections overlays are deliberately *off* by default: the public
#: Mainline DHT rendezvous needs no setup from anyone and is what lets two
#: strangers on opposite sides of the world meet.
TRANSPORT_DHT = "dht"
#: Let Fi.Net measure the public DHT routers and use the fastest one.  The
#: discovery scope is the same as ``dht`` — only the seed list is chosen for
#: the user instead of being the compiled-in default.
TRANSPORT_AUTO = "auto"
TRANSPORT_BOOTSTRAP = "bootstrap"
TRANSPORT_CONNECTIONS = "connections"
#: "Your Server": a Fi.Net server the user runs themselves (``server.py`` on a
#: rented machine).  Every client pointed at it stays connected to it, uses it
#: as the relay and finds the others through it — no public DHT involved.
TRANSPORT_SERVER = "server"
TRANSPORT_MODES = (
    TRANSPORT_AUTO,
    TRANSPORT_DHT,
    TRANSPORT_BOOTSTRAP,
    TRANSPORT_CONNECTIONS,
    TRANSPORT_SERVER,
)
DEFAULT_TRANSPORT_MODE = TRANSPORT_DHT

#: DHT networks a user can pick.  "mainline" is the public BitTorrent DHT and
#: needs no configuration; "custom" lets a group run its own router set.
DHT_NETWORK_MAINLINE = "mainline"
DHT_NETWORK_CUSTOM = "custom"
DHT_NETWORKS = (DHT_NETWORK_MAINLINE, DHT_NETWORK_CUSTOM)
DEFAULT_DHT_NETWORK = DHT_NETWORK_MAINLINE

#: The well-known public routers, exposed so the Settings dialog can show the
#: user exactly which network they are on.
#: Public Mainline DHT bootstrap routers.  ``router.bitcomet.com`` used to be
#: here but no longer resolves, and a dead seed costs a full RPC timeout on
#: every bootstrap pass while adding nothing.  Keep this list in sync with
#: ``mainline_dht.DEFAULT_BOOTSTRAP``: Settings shows these to the user, and
#: the client actually contacts the other list.
DEFAULT_DHT_ROUTERS: list[str] = [
    "router.bittorrent.com:6881",
    "router.utorrent.com:6881",
    "dht.transmissionbt.com:6881",
    "dht.libtorrent.org:25401",
    "router.bitfred.com:6881",
]

# ── DoS hardening ────────────────────────────────────────────────────────────
#: Per-peer inbound budget.  A socket that floods faster than this is a DoS
#: source, not a peer: refresh rate is packets/second and burst is the credit a
#: quiet peer may save up.  A peer that spends its credit repeatedly is dropped
#: so one node cannot starve the others.
MAX_PACKETS_PER_SEC = 60
PACKET_BURST = 200
#: How many times a peer may exhaust its budget before it is disconnected.
RATE_LIMIT_STRIKES = 3
#: Per-source UDP budget.  UDP has no connection, so there is no socket to
#: close: the only defence is to stop reading from that address.  Tighter than
#: the TCP budget because a datagram is cheap to forge and one inbound packet
#: can otherwise be amplified into one outbound packet per known peer.
UDP_MAX_PACKETS_PER_SEC = 30
UDP_PACKET_BURST = 60

#: A file received over the chunked relay is staged in TEMP_DIR, and it can be
#: as large as the administrator's limit allows.  Unlike the small cached
#: thumbnails, leaving those behind would quietly fill the disk, so they are
#: pruned: anything past the TTL goes, and a size cap bounds the directory even
#: when transfers keep arriving.  The minimum-keep window stops a fresh
#: transfer being deleted out from under a chat window that is still showing it.
RELAY_TEMP_TTL_SECONDS = 24 * 3600
RELAY_TEMP_MIN_KEEP_SECONDS = 3600
RELAY_TEMP_MAX_BYTES = 2 * 1024 * 1024 * 1024

#: How long to wait for the local router to accept a port mapping.
NAT_MAPPING_LIFETIME = 3600

# WebRTC STUN
STUN_SERVERS = [
    {"urls": "stun:stun.l.google.com:19302"},
    {"urls": "stun:stun1.l.google.com:19302"},
]


_CUSTOM_ICE_SERVERS: list[dict[str, str]] = []


def _parse_ice_entry(raw: str) -> Optional[dict[str, str]]:
    text = str(raw or "").strip()
    if not text:
        return None
    if not text.startswith(("stun:", "turn:", "turns:")):
        text = "turn:" + text
    scheme, rest = text.split(":", 1)
    if "@" in rest:
        creds, hostport = rest.split("@", 1)
        if ":" in creds:
            user, cred = creds.split(":", 1)
        else:
            user, cred = creds, ""
        entry: dict[str, str] = {"urls": f"{scheme}:{hostport}"}
        if user:
            entry["username"] = user
        if cred:
            entry["credential"] = cred
        return entry
    return {"urls": text}


def set_custom_ice_servers(urls: Optional[list[str]], own_server: str = "") -> None:
    """Configure user-supplied TURN/STUN relays for WebRTC calls & voice rooms."""
    parsed: list[dict[str, str]] = []
    for item in urls or []:
        entry = _parse_ice_entry(item)
        if entry is not None:
            parsed.append(entry)
    own = str(own_server or "").strip()
    if own and not any(own in s.get("urls", "") for s in parsed):
        parsed.append({"urls": f"stun:{own}"})
    _CUSTOM_ICE_SERVERS[:] = parsed


def webrtc_ice_servers() -> list[dict[str, str]]:
    """Return STUN plus configured/environment TURN relays."""
    servers = list(STUN_SERVERS)
    turn_url = os.environ.get("FINET_TURN_URL", "").strip()
    turn_user = os.environ.get("FINET_TURN_USERNAME", "").strip()
    turn_password = os.environ.get("FINET_TURN_PASSWORD", "")
    if turn_url and turn_user and turn_password:
        servers.append({"urls": turn_url, "username": turn_user, "credential": turn_password})
    servers.extend(_CUSTOM_ICE_SERVERS)
    return servers


FILE_CHUNK_SIZE = 512 * 1024


def _seed_dir(target: Path, source: Path) -> None:
    """Copy a bundled resource tree into a writable location on first run.

    Sounds and banword lists live next to the executable so users can add or
    edit their own entries; the packaged copies are the initial seed.  Existing
    files are never overwritten, so a user's edits survive upgrades.
    """
    if not source.is_dir():
        return
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    try:
        items = list(source.iterdir())
    except OSError:
        return
    for item in items:
        dest = target / item.name
        if dest.exists():
            continue
        try:
            if item.is_file():
                shutil.copy2(item, dest)
        except OSError:
            continue


def resolve_downloads_dir(configured: str | os.PathLike[str] | None = None) -> Path:
    """Return the folder where received files should be saved.

    ``configured`` is the value stored on the account (a folder chosen in
    Settings).  It may be relative, in which case it is resolved against the
    data root, or empty, in which case the default ``files`` folder next to the
    executable is used.  Callers that write are responsible for creating it.
    """
    if configured:
        raw = str(configured).strip()
        if raw and raw not in (".", ".."):
            try:
                candidate = Path(os.path.expanduser(raw))
            except (TypeError, ValueError):
                candidate = None
            if candidate is not None:
                return candidate if candidate.is_absolute() else DATA_ROOT / candidate
    return DOWNLOADS_DIR


def ensure_runtime_dirs() -> None:
    """Create every *writable* directory and seed user-editable resources.

    Read-only bundle directories (``resources/``, icons) are intentionally not
    created here: in a packaged build they are already present and may live on
    a read-only volume.
    """
    for d in (USERS_DIR, DOWNLOADS_DIR, TEMP_DIR, DATA_DIR, SOUNDS_DIR, BANWORDS_DIR, APP_ICONS_DIR):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            # A missing directory is reported by the feature that needs it;
            # startup must not fail because of one unwritable location.
            continue
    _seed_dir(SOUNDS_DIR, RESOURCES_DIR / "sounds")
    _seed_dir(BANWORDS_DIR, RESOURCES_DIR / "banwords")


def env_port(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def lan_udp_port() -> int:
    """The UDP port LAN discovery announces on.

    ``FINET_LAN_UDP_PORT`` moves a test run off the production port, so a test
    node never shows up as a neighbour in a real Fi.Net window on the same
    machine.  Only a real port number is accepted; anything else falls back.
    """
    try:
        port = int(os.environ.get("FINET_LAN_UDP_PORT", ""))
    except ValueError:
        return DEFAULT_UDP_DISCOVERY_PORT
    return port if 1 <= port <= 65535 else DEFAULT_UDP_DISCOVERY_PORT

