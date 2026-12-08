"""Headless Fi.Net server for the "Your Server" connection method.

A user with a rented VPS runs ``python server.py`` there.  The process keeps a
stable identity in a small JSON file, joins the public DHT mesh as a dedicated
node, accepts clients, relays for them and answers ``server_info`` with its
name, load and uptime.

The identity is deliberately *not* an encrypted ``.fdbt`` account: a server has
nobody to type a password, and it must be able to restart unattended.  The file
is protected with owner-only permissions instead: ``0600`` mode bits on POSIX,
and an explicit DACL on Windows (where the mode passed to ``os.open`` does not
restrict anything).  The permissions are re-applied on every load, so a file
copied from another machine cannot stay readable by every local account.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from finet.core.account import Account
from finet.core.config import DEFAULT_TCP_PORT
from finet.core.e2ee import public_key_b64
from finet.core.identity import (
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.network.relay import MAX_RELAY_CLIENTS

logger = logging.getLogger("finet.server")

IDENTITY_FILE = "server-identity.json"
DEFAULT_DATA_DIR = Path.home() / ".finet-server"


def _owner_principal() -> str:
    """The current Windows account in ``DOMAIN\\user`` form, when known."""
    user = str(os.environ.get("USERNAME") or "").strip()
    domain = str(os.environ.get("USERDOMAIN") or "").strip()
    return f"{domain}\\{user}" if user and domain else user


def _restrict_identity_file(path: Path) -> None:
    """Make the identity file readable only by its owner.

    POSIX mode bits are enough there.  Windows ignores the mode passed to
    ``os.open``, so the file keeps the ACL inherited from its directory; on a
    shared host that can expose the private key to every local account.  The
    DACL is replaced with the current account plus SYSTEM and Administrators,
    and inheritance is removed.  Failures are logged, never fatal: the server
    must still start where ``icacls`` is unavailable.
    """
    try:
        os.chmod(path, 0o600)
    except OSError:
        logger.debug("could not set 0600 on %s", path, exc_info=True)
    if os.name != "nt":
        return
    principal = _owner_principal()
    if not principal:
        logger.warning("cannot determine the owner of %s; ACL left unchanged", path)
        return
    try:
        done = subprocess.run(
            [
                "icacls", str(path),
                "/inheritance:r",
                "/grant:r", f"{principal}:F",
                "/grant:r", "*S-1-5-18:F",       # LOCAL SYSTEM
                "/grant:r", "*S-1-5-32-544:F",   # Administrators
            ],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("could not restrict the ACL of %s: %s", path, exc)
        return
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip()
        logger.warning(
            "could not restrict the ACL of %s: %s",
            path,
            detail or f"icacls exited with {done.returncode}",
        )


def _write_identity(path: Path, payload: str) -> None:
    """Create the identity atomically, so a crash never leaves a half key."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp, flags, 0o600)
        try:
            data = payload.encode("utf-8")
            while data:
                written = os.write(fd, data)
                if written <= 0:
                    raise OSError("short write while saving the server identity")
                data = data[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        _restrict_identity_file(tmp)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def load_or_create_identity(data_dir: Path, name: str) -> Account:
    """Load the persistent identity, creating it on first start.

    The same file must produce the same Fi.nID forever: clients reach the
    server by its address, but its relay advertisements, public profile and
    room identity all key off this identity.
    """
    path = Path(data_dir) / IDENTITY_FILE
    if path.is_symlink():
        # A link planted in the data directory could point the server at a
        # file it does not own; refuse instead of following it.
        raise RuntimeError(
            f"{path} is a symbolic link; refusing to use it as the server identity"
        )
    if path.is_file():
        # Re-apply the owner-only ACL: the file may have been copied from a
        # machine or a directory where every local user could read it.
        _restrict_identity_file(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return Account.from_dict(data)
        except Exception as exc:  # noqa: BLE001 - a corrupt file must be visible
            raise RuntimeError(
                f"{path} exists but cannot be read ({exc}); move it aside to "
                "generate a new server identity"
            ) from exc
    if path.exists():
        raise RuntimeError(
            f"{path} exists but is not a regular file; move it aside to "
            "generate a new server identity"
        )

    seed, salt = generate_identity_seed(name, "#7fd1ff", "Verdana", "Verdana", "fi-server")
    pub, priv = generate_peer_keypair_material(seed)
    account = Account(
        name=name,
        password_hash="",
        password_salt=salt.hex(),
        color="#7fd1ff",
        n_font="Verdana",
        m_font="Verdana",
        nid=generate_nid(seed),
        linklocal=generate_linklocal(seed),
        identity_salt=salt.hex(),
        peer_pub=pub.hex(),
        peer_priv_enc=priv.hex(),
        snpid=generate_snpid(seed),
        ecdh_pub=public_key_b64(priv),
        status="online",
        description="Dedicated Fi.Net server",
    )
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(account.to_dict(), ensure_ascii=False, indent=2)
    # Owner-only from the first byte: the file holds the identity private key.
    _write_identity(path, payload)
    logger.info("Created a new server identity in %s", path)
    return account


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="server.py",
        description="Run a dedicated Fi.Net server for the 'Your Server' mode.",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_TCP_PORT,
                        help=f"TCP port to listen on (default: {DEFAULT_TCP_PORT})")
    parser.add_argument("--name", default="Fi.Net Server",
                        help="Server name shown to clients")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR),
                        help=f"Where the server identity is kept (default: {DEFAULT_DATA_DIR})")
    parser.add_argument("--max-clients", type=int, default=MAX_RELAY_CLIENTS,
                        help=f"How many clients may relay through the server (default: {MAX_RELAY_CLIENTS})")
    parser.add_argument("--no-nat", action="store_true",
                        help="Do not ask the router to forward the port")
    parser.add_argument("--status-interval", type=float, default=60.0,
                        help="Seconds between status lines (default: 60)")
    parser.add_argument("--verbose", action="store_true", help="Debug logging")
    return parser


def _install_stop_handler(stop: asyncio.Event) -> None:
    """Turn Ctrl+C / SIGTERM into a clean shutdown on every platform.

    ``add_signal_handler`` is not implemented on Windows, so the fallback uses
    ``signal.signal`` and hops back onto the loop thread.
    """
    loop = asyncio.get_running_loop()

    def request_stop(*_args) -> None:
        loop.call_soon_threadsafe(stop.set)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            try:
                signal.signal(sig, request_stop)
            except (ValueError, OSError):
                pass


async def serve(args: argparse.Namespace) -> int:
    """Start the node and stay up until interrupted."""
    from finet.network.node import FinetNode

    data_dir = Path(args.data_dir).expanduser()
    account = load_or_create_identity(data_dir, args.name)
    account.nat_enabled = not args.no_nat

    port = int(args.port)
    if not (0 <= port <= 65535):
        raise ValueError(f"Port out of range: {port}")
    node = FinetNode(account, port=port)
    node.dedicated = True
    node.server_name = args.name
    node.relay_service.max_clients = max(1, int(args.max_clients))

    stop = asyncio.Event()
    _install_stop_handler(stop)
    started = time.time()

    try:
        await node.start()
        if node_has_rendezvous(node):
            discovery = f"DHT state: {node.network_status()['dht'].get('state', '?')}"
        else:
            discovery = "DHT unavailable"
        print(
            f"Fi.Net server '{args.name}' is listening on port {node.port} "
            f"({discovery})",
            flush=True,
        )
        logger.info("Server identity %s", account.nid)
        logger.info("Relay capacity: %d clients", node.relay_service.max_clients)

        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=max(1.0, args.status_interval))
            except asyncio.TimeoutError:
                pass
            if stop.is_set():
                break
            info = node.server_info()
            print(
                "status: "
                f"uptime={info['uptime']}s clients={info['clients']}/{info['capacity']} "
                f"peers={info['peers']} rooms={info['rooms']}",
                flush=True,
            )
    finally:
        print("Stopping the server...", flush=True)
        await node.stop()
        print(f"Server stopped after {int(time.time() - started)}s.", flush=True)
    return 0


def node_has_rendezvous(node) -> bool:
    return getattr(node, "_rendezvous", None) is not None


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        return asyncio.run(serve(args))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:  # noqa: BLE001 - a server must say why it died
        logger.error("Server failed: %s", exc, exc_info=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
