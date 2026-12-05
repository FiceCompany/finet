"""Tests for the "Your Server" connection method.

The feature is only useful if three things hold, and each has its own way of
failing silently:

* the server keeps one identity across restarts — clients key rooms, relay
  records and profiles off it, so a regenerated nid orphans every client;
* an address typed by a human is parsed the way they meant it — a one-character
  mistake must be reported, not dialled;
* pointing a client at a running server really produces a connected link, a
  relay registration and a ``server_info`` report, because those three are what
  the Network tab promises to show.
"""
from __future__ import annotations

import asyncio
import os
import stat
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.core.account import Account  # noqa: E402
from finet.core.config import DEFAULT_TCP_PORT, TRANSPORT_DHT, TRANSPORT_SERVER  # noqa: E402
from finet.core.e2ee import public_key_b64  # noqa: E402
from finet.core.identity import (  # noqa: E402
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.network.node import FinetNode  # noqa: E402
from finet.network.relay import MAX_RELAY_CLIENTS, ROLE_DIRECT  # noqa: E402
from finet.server_node import (  # noqa: E402
    IDENTITY_FILE,
    build_parser,
    load_or_create_identity,
)

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    suffix = f"  ({detail})" if detail else ""
    print(f"  [{'ok' if passed else 'FAIL'}] {label}{suffix}")


def run(coro):
    return asyncio.run(coro)


async def wait_for(predicate, timeout: float = 12.0, interval: float = 0.1) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return predicate()


def make_account(name: str, **kwargs) -> Account:
    seed, salt = generate_identity_seed(name, "#ffffff", "Verdana", "Verdana", "x")
    pub, priv = generate_peer_keypair_material(seed)
    salt_hex = salt.hex()
    return Account(
        name=name, password_hash="x", password_salt=salt_hex, color="#ffffff",
        n_font="Verdana", m_font="Verdana", nid=generate_nid(seed),
        linklocal=generate_linklocal(seed), identity_salt=salt_hex,
        peer_pub=pub.hex(), peer_priv_enc=priv.hex(), snpid=generate_snpid(seed),
        ecdh_pub=public_key_b64(priv), **kwargs,
    )


# ---------------------------------------------------------------------------
def test_server_identity() -> None:
    """The identity file must be stable, private and honest when corrupt."""
    print("\n-- your server: persistent identity --")
    with tempfile.TemporaryDirectory() as tmp:
        data_dir = Path(tmp) / "vps"
        first = load_or_create_identity(data_dir, "VPS One")
        path = data_dir / IDENTITY_FILE
        check("the identity file is created", path.is_file(), str(path))
        check("the identity has a Fi.nID",
              len(first.nid) == 87
              and all(c in "0123456789abcdef" for c in first.nid.lower()),
              str(first.nid)[:16])
        check("the identity has peer key material",
              bool(first.peer_pub) and bool(first.peer_priv_enc))

        # The file holds a private key; it must not be world-readable.  Windows
        # has no POSIX mode bits, so the assertion only applies where they mean
        # something — the creation path still passes 0600 there.
        if os.name != "nt":
            mode = stat.S_IMODE(path.stat().st_mode)
            check("the identity file is owner-only", mode == 0o600, oct(mode))

        second = load_or_create_identity(data_dir, "Ignored On Reload")
        check("a restart keeps the same Fi.nID", second.nid == first.nid)
        check("a restart keeps the same link-local", second.linklocal == first.linklocal)
        check("a restart keeps the same peer key", second.peer_pub == first.peer_pub)

        # A file copied from a looser directory must be tightened on load, not
        # only on the first creation.
        if os.name != "nt":
            path.chmod(0o644)
            load_or_create_identity(data_dir, "VPS One")
            mode = stat.S_IMODE(path.stat().st_mode)
            check("a reload re-tightens owner-only permissions", mode == 0o600, oct(mode))

        # A corrupt identity must fail loudly: silently minting a new one would
        # orphan every client while looking like a normal start.
        path.write_text("{not json", encoding="utf-8")
        raised = ""
        try:
            load_or_create_identity(data_dir, "VPS One")
        except RuntimeError as exc:
            raised = str(exc)
        check("a corrupt identity is reported, not replaced",
              "cannot be read" in raised and "move it aside" in raised, raised[:60])
        check("a corrupt identity is left on disk",
              path.read_text(encoding="utf-8") == "{not json")


def test_server_cli() -> None:
    """The runner's defaults are the documented ones."""
    print("\n-- your server: command line --")
    parser = build_parser()
    defaults = parser.parse_args([])
    check("the default port is the Fi.Net port", defaults.port == DEFAULT_TCP_PORT)
    check("the default name is presentable", defaults.name == "Fi.Net Server")
    check("the default relay capacity is the shared limit",
          defaults.max_clients == MAX_RELAY_CLIENTS)
    check("NAT mapping is on by default", defaults.no_nat is False)

    custom = parser.parse_args(
        ["--port", "1234", "--name", "Fice VPS", "--max-clients", "7", "--no-nat"]
    )
    check("the port can be overridden", custom.port == 1234)
    check("the name can be overridden", custom.name == "Fice VPS")
    check("the relay capacity can be overridden", custom.max_clients == 7)
    check("NAT mapping can be turned off", custom.no_nat is True)


def test_server_address_parsing() -> None:
    """What a user types must mean what they expect."""
    print("\n-- your server: address parsing --")
    cases = {
        "vps.example.com": ("vps.example.com", DEFAULT_TCP_PORT),
        "vps.example.com:1234": ("vps.example.com", 1234),
        "tcp://vps.example.com:1234": ("vps.example.com", 1234),
        "tcp://vps.example.com:1234/": ("vps.example.com", 1234),
        " 10.0.0.5:9400 ": ("10.0.0.5", 9400),
        "[2001:db8::1]:9500": ("2001:db8::1", 9500),
        "[2001:db8::1]": ("2001:db8::1", DEFAULT_TCP_PORT),
        "tcp://[::1]:9600": ("::1", 9600),
    }
    for address, expected in cases.items():
        try:
            got = FinetNode.parse_server_address(address)
        except ValueError as exc:
            got = f"ValueError: {exc}"
        check(f"parses {address!r}", got == expected, f"got {got!r}")

    for address in ("", "host:0", "host:70000", "host:not-a-port", "tcp://"):
        raised = False
        try:
            FinetNode.parse_server_address(address)
        except ValueError:
            raised = True
        check(f"rejects {address!r}", raised)


def test_client_links_to_a_running_server() -> None:
    """A dedicated server and a client pointed at it must really connect.

    The client is switched into ``server`` mode through the same two node calls
    the Network tab makes (``set_own_server`` then ``set_transport_mode``), so
    this covers the whole path the user drives, not a hand-rolled connection.
    """

    async def main() -> None:
        server_account = make_account("vps-owner")
        client_account = make_account("laptop")
        # Keep the test off UPnP and the public DHT: the link under test is the
        # direct TCP one, and neither node needs discovery to reach localhost.
        server_account.nat_enabled = False
        client_account.nat_enabled = False

        server = FinetNode(server_account, port=0)
        server.dedicated = True
        server.server_name = "Fice VPS"
        server.relay_service.max_clients = 4
        client = FinetNode(client_account, port=0)

        await server.start()
        await client.start()
        try:
            for node in (server, client):
                if node._rendezvous:
                    node._rendezvous.stop()
                    node._rendezvous = None

            check("the dedicated server listens", server.port > 0, str(server.port))
            check("a dedicated server is reachable by definition",
                  server.is_reachable() and server.role == ROLE_DIRECT)
            check("it reports its configured name",
                  server.server_info()["name"] == "Fice VPS")
            check("it honours the relay capacity it was given",
                  server.server_info()["capacity"] == 4)

            # ── the two calls the Network tab makes ────────────────────────
            client.set_own_server(f"tcp://127.0.0.1:{server.port}")
            client.set_transport_mode(TRANSPORT_SERVER)
            check("entering server mode drops the DHT rendezvous",
                  client._rendezvous is None)

            status: dict = {}
            for _ in range(120):
                await asyncio.sleep(0.1)
                status = client.own_server_status()
                if status.get("state") == "connected" and (status.get("info") or {}).get("name"):
                    break

            check("the client adopts the server",
                  status.get("state") == "connected",
                  f"state={status.get('state')} err={status.get('error')}")
            check("the server as relay is adopted",
                  status.get("relay") is True)
            check("the status names the address the user typed",
                  status.get("address") == f"tcp://127.0.0.1:{server.port}")
            info = status.get("info") or {}
            check("the server answers server_info", info.get("name") == "Fice VPS",
                  repr(info.get("name")))
            check("the report carries its capacity", info.get("capacity") == 4,
                  repr(info.get("capacity")))
            check("the report counts this client", info.get("clients") == 1,
                  repr(info.get("clients")))
            check("the report carries uptime", int(info.get("uptime", -1)) >= 0,
                  repr(info.get("uptime")))

            # ── and leaving the mode tears the link down ───────────────────
            client.set_transport_mode(TRANSPORT_DHT)
            check("leaving server mode reports idle",
                  client.own_server_status()["state"] == "idle")
            check("leaving server mode drops the link", client._own_server_conn is None)

            # A malformed address must stop at parsing, not dial.
            bad_account = make_account("bad-address")
            bad_account.nat_enabled = False
            bad = FinetNode(bad_account, port=0)
            await bad.start()
            try:
                if bad._rendezvous:
                    bad._rendezvous.stop()
                    bad._rendezvous = None
                bad.set_own_server("vps.example.com:70000")
                bad.set_transport_mode(TRANSPORT_SERVER)
                bad_status: dict = {}
                for _ in range(50):
                    await asyncio.sleep(0.05)
                    bad_status = bad.own_server_status()
                    if bad_status.get("state") == "invalid":
                        break
                check("a bad port is reported as invalid, not dialled",
                      bad_status.get("state") == "invalid",
                      f"state={bad_status.get('state')}")
                check("the invalid address carries a reason",
                      bool(bad_status.get("error")))
            finally:
                await bad.stop()
        finally:
            await client.stop()
            await server.stop()

    run(main())


def test_two_clients_see_each_other() -> None:
    """Two people on the same user-run server must find each other.

    Both clients are behind simulated hard NAT: LAN discovery is off and
    neither advertises a dialable address, so the server is the only path.
    BayEvery used to work because it is gossip, while Fi.Connections showed
    every co-client as offline and nothing could be routed to them.  The
    roster the server now pushes is what makes each client a live peer.
    """

    async def main() -> None:
        server_account = make_account("vps-roster")
        a_account = make_account("alpha")
        b_account = make_account("bravo")
        for acc in (server_account, a_account, b_account):
            acc.nat_enabled = False

        server = FinetNode(server_account, port=0)
        server.dedicated = True
        server.server_name = "Fice VPS"
        a = FinetNode(a_account, port=0)
        b = FinetNode(b_account, port=0)
        for node in (server, a, b):
            # All three share one machine in the test; LAN auto-dial would
            # connect the clients directly and hide whether the server roster
            # is what makes them visible.
            node._start_lan_discovery = lambda: None

        await server.start()
        await a.start()
        await b.start()
        try:
            for node in (server, a, b):
                if node._lan:
                    node._lan.stop()
                    node._lan = None
                if node._rendezvous:
                    node._rendezvous.stop()
                    node._rendezvous = None

            for client in (a, b):
                # Hard NAT: no dialable address in any record.
                client._advertised_addresses = lambda public_ip: []
                client.set_own_server(f"127.0.0.1:{server.port}")
                client.set_transport_mode(TRANSPORT_SERVER)

            connected = await wait_for(lambda: all(
                c.own_server_status().get("state") == "connected" for c in (a, b)
            ))
            check("both clients register with the user-run server", connected,
                  str([c.own_server_status().get("state") for c in (a, b)]))
            check("the server counts both clients",
                  len(server.relay_service.clients) == 2,
                  str(list(server.relay_service.clients)))

            on_roster = await wait_for(lambda: (
                b_account.nid in a._relay_peers
                and a_account.nid in b._relay_peers
                and getattr(a._relay_peers.get(b_account.nid), "from_roster", False)
                and getattr(b._relay_peers.get(a_account.nid), "from_roster", False)
            ))
            check("the server tells each client who else is on it", on_roster,
                  f"A={list(a._relay_peers)} B={list(b._relay_peers)}")

            net = a.create_network("VPS LAN")
            net_id = net["id"]
            b.join_network(net_id, "VPS LAN")

            def seen(node, other) -> bool:
                return any(
                    m["nid"] == other.account.nid and m["online"]
                    for m in node.network_peers(net_id)
                )

            visible = await wait_for(lambda: seen(a, b) and seen(b, a), timeout=20.0)
            check("both see each other online in Fi.Connections", visible,
                  f"A={[(m['nid'][:6], m['online']) for m in a.network_peers(net_id)]} "
                  f"B={[(m['nid'][:6], m['online']) for m in b.network_peers(net_id)]}")

            received: list = []
            a.on_packet = lambda peer_id, pkt: received.append(pkt)
            sent = await b.send_to_nid(a_account.nid, {
                "action": "finet/probe",
                "protocol": "finet/control",
                "payload": {"marker": "through-the-vps"},
            })
            delivered = await wait_for(lambda: any(
                (p.get("payload") or {}).get("marker") == "through-the-vps"
                for p in received
            ), timeout=8.0)
            check("a client can send to the other through the server",
                  sent and delivered, f"sent={sent} received={len(received)}")

            sid = "SRV-VPS-PUBLIC"
            a.hosted_servers[sid] = {
                "id": sid, "name": "VPS Room", "owner_nid": a_account.nid,
                "config": {"public": True}, "ipv4": "127.0.0.1", "port": a.port,
            }
            a.announce_public_server(a.hosted_servers[sid])
            check("the room is published without a configured bootstrap",
                  (a.dht.get(f"/finet/pub-srv/{sid}") or {}).get("bootstrap") == "",
                  repr((a.dht.get(f"/finet/pub-srv/{sid}") or {}).get("bootstrap")))
            listed = await wait_for(lambda: any(
                rec.get("server_id") == sid for rec in b.list_public_servers()
            ), timeout=20.0)
            check("the other client lists the public room", listed,
                  str(b.list_public_servers()))

            await a.stop()
            dropped = await wait_for(
                lambda: a_account.nid not in b._relay_peers and not seen(b, a),
                timeout=15.0,
            )
            check("the roster drops the client that left", dropped,
                  f"relay_peers={list(b._relay_peers)}")
        finally:
            for node in (a, b, server):
                await node.stop()

    run(main())


def main() -> int:
    test_server_identity()
    test_server_cli()
    test_server_address_parsing()
    test_client_links_to_a_running_server()
    test_two_clients_see_each_other()

    passed = sum(1 for _, ok in checks if ok)
    print()
    print(f"Your Server checks: {passed}/{len(checks)} passed")
    if passed != len(checks):
        for label, ok in checks:
            if not ok:
                print("  FAILED:", label)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
