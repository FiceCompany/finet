"""Tests for automatic DHT selection and «use several networks».

Two features live here because they share the same scope machinery:

* «Автоматическое определение» measures the configured DHT routers and keeps
  the fastest one as the preferred seed.  The measurement must be real (one
  ping per router, matched by transaction id) and must never block the node's
  event loop.
* «Использовать несколько сетей» is a scope union, not another transport
  mode: BayEvery and Fi.Servers keep working through every configured network,
  and the extra DHT servers are additive rather than replacing Mainline.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

from finet.core.account import Account, update_mutable_profile  # noqa: E402
from finet.core.config import (  # noqa: E402
    DHT_NETWORK_CUSTOM,
    DHT_NETWORK_MAINLINE,
    TRANSPORT_AUTO,
    TRANSPORT_BOOTSTRAP,
    TRANSPORT_CONNECTIONS,
    TRANSPORT_DHT,
    TRANSPORT_MODES,
    TRANSPORT_SERVER,
)
from finet.core.e2ee import public_key_b64  # noqa: E402
from finet.core.identity import (  # noqa: E402
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.network.mainline_dht import (  # noqa: E402
    MainlineRendezvous,
    mesh_infohash,
    nid_infohash,
)
from finet.network.node import FinetNode  # noqa: E402
from finet.ui.i18n import T  # noqa: E402
from finet.ui.network_scope import account_tokens, network_badge, scope_label  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    suffix = f"  ({detail})" if detail else ""
    print(f"  [{'ok' if passed else 'FAIL'}] {label}{suffix}")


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


_APP = None


def qt_app():
    global _APP
    from PyQt6.QtWidgets import QApplication

    if _APP is None:
        _APP = QApplication.instance() or QApplication([])
    return _APP


# ---------------------------------------------------------------------------
def test_account_persistence() -> None:
    print("\n-- account defaults and persistence --")
    check("automatic detection is a real transport mode",
          TRANSPORT_AUTO in TRANSPORT_MODES, str(TRANSPORT_MODES))
    account = make_account("autodef")
    check("existing accounts start without extra DHT servers",
          account.dht_servers == [], str(account.dht_servers))
    check("existing accounts start on a single network",
          account.multi_network is False)
    check("existing accounts have no explicit extra networks",
          account.active_networks is None, str(account.active_networks))

    round_trip = Account.from_dict(account.to_dict())
    check("the extra DHT server list survives a round trip",
          round_trip.dht_servers == [])
    check("the multi-network flag survives a round trip",
          round_trip.multi_network is False)
    check("the explicit network list survives a round trip",
          round_trip.active_networks is None)

    update_mutable_profile(
        account, "pw",
        dht_servers=["dht.example.net:6881", " 10.0.0.5:6882 ", ""],
        multi_network=True,
    )
    check("extra DHT servers are trimmed and blanks dropped",
          account.dht_servers == ["dht.example.net:6881", "10.0.0.5:6882"],
          str(account.dht_servers))
    check("the multi-network flag is stored", account.multi_network is True)

    update_mutable_profile(
        account, "pw",
        active_networks=["connections", "bogus", "server", "dht", "connections"],
    )
    check("extra networks are normalised to known tokens",
          account.active_networks == [TRANSPORT_CONNECTIONS, TRANSPORT_SERVER],
          str(account.active_networks))

    saved = Account.from_dict(account.to_dict())
    check("saved extra servers reload", saved.dht_servers == account.dht_servers)
    check("saved multi-network choice reloads", saved.multi_network is True)
    check("saved extra networks reload",
          saved.active_networks == [TRANSPORT_CONNECTIONS, TRANSPORT_SERVER],
          str(saved.active_networks))


def test_auto_router_selection() -> None:
    print("\n-- automatic DHT router selection --")
    rendezvous = MainlineRendezvous(on_peers=lambda _peers, _key: None)

    def fake_resolve() -> None:
        rendezvous._seeds = [("slow.example", 6881), ("fast.example", 6882)]

    def fake_probe(seeds, timeout):
        return {"slow.example:6881": 240.0, "fast.example:6882": 35.0}

    rendezvous._resolve_seeds = fake_resolve
    rendezvous._probe_routers = fake_probe
    best = rendezvous.select_best_router(timeout=0.01)
    check("the fastest answering router wins", best == "fast.example:6882", best)
    check("the winner is reported to the UI",
          rendezvous.status()["auto_best"] == "fast.example:6882")
    check("every measured router is reported",
          rendezvous.status()["auto_probes"] == fake_probe([], 0))
    check("the winner becomes the preferred seed",
          rendezvous._preferred_seed == ("fast.example", 6882))
    check("the winner is dialled first",
          rendezvous._seeds[0] == ("fast.example", 6882), str(rendezvous._seeds))

    def no_answer(seeds, timeout):
        return {}

    rendezvous._probe_routers = no_answer
    best = rendezvous.select_best_router(timeout=0.01)
    check("no answer leaves the previous choice intact",
          best == "" and rendezvous._preferred_seed == ("fast.example", 6882))

    rendezvous.set_auto(True)
    check("auto mode is reported", rendezvous.status()["auto"] is True)
    rendezvous.set_auto(False)
    check("turning auto off forgets the preferred seed",
          rendezvous.status()["auto"] is False and rendezvous._preferred_seed is None)


def test_auto_scope() -> None:
    print("\n-- automatic mode uses the DHT scope --")
    account = make_account("autoscope", transport_mode=TRANSPORT_AUTO)
    node = FinetNode(account, port=0)
    calls: list[str] = []
    node._auto_select_routers = lambda rendezvous: calls.append("probed")
    node._running = True
    node._start_rendezvous()
    try:
        check("automatic mode starts a rendezvous", node._rendezvous is not None)
        if node._rendezvous:
            keys = set(node._rendezvous._registered.keys())
            check("automatic mode joins the global mesh", mesh_infohash() in keys)
            check("automatic mode announces its Fi.nID",
                  nid_infohash(account.nid) in keys)
            check("automatic selection is enabled on the rendezvous",
                  node._rendezvous.status()["auto"] is True)
        check("automatic mode does not wait for the UI to probe", calls == ["probed"])
        check("the node reports the automatic method", node.network_tokens() == [TRANSPORT_AUTO])
        status = node.network_status()
        check("the snapshot names the automatic method",
              status["network_methods"] == [TRANSPORT_AUTO], str(status["network_methods"]))
        check("the snapshot says a single network is in use",
              status["multi_network"] is False)
    finally:
        node._running = False
        if node._rendezvous:
            node._rendezvous.stop()


def test_multi_network_scopes() -> None:
    print("\n-- several networks at once --")
    account = make_account(
        "multiscope", transport_mode=TRANSPORT_BOOTSTRAP,
        bootstrap_peers=["tcp://bootstrap.example:9400"],
        own_server="tcp://server.example:9400",
    )
    node = FinetNode(account, port=0)
    check("without the flag only the selected method is live",
          node._active_scopes() == {TRANSPORT_BOOTSTRAP},
          str(node._active_scopes()))
    check("without the flag the token list is just the method",
          node.network_tokens() == [TRANSPORT_BOOTSTRAP])

    node.multi_network = True
    scopes = node._active_scopes()
    check("the public DHT is joined", TRANSPORT_DHT in scopes)
    check("Fi.Connections is joined", TRANSPORT_CONNECTIONS in scopes)
    check("a configured bootstrap is joined", TRANSPORT_BOOTSTRAP in scopes)
    check("a configured own server is joined", TRANSPORT_SERVER in scopes)
    check("the bootstrap transport mode no longer limits discovery",
          node.network_tokens() == [
              TRANSPORT_DHT, TRANSPORT_BOOTSTRAP,
              TRANSPORT_CONNECTIONS, TRANSPORT_SERVER,
          ], str(node.network_tokens()))
    check("the global mesh is considered live", node._uses_global_mesh() is True)

    without_optional = FinetNode(make_account("multinone", transport_mode=TRANSPORT_DHT), port=0)
    without_optional.multi_network = True
    check("without bootstrap/server only DHT and Fi.Connections are live",
          without_optional.network_tokens() == [TRANSPORT_DHT, TRANSPORT_CONNECTIONS],
          str(without_optional.network_tokens()))

    auto_multi = FinetNode(make_account("multiauto", transport_mode=TRANSPORT_AUTO), port=0)
    auto_multi.multi_network = True
    check("automatic selection survives the multi-network union",
          TRANSPORT_AUTO in auto_multi._active_scopes())
    check("automatic selection is not itself listed as a network",
          auto_multi.network_tokens() == [TRANSPORT_DHT, TRANSPORT_CONNECTIONS],
          str(auto_multi.network_tokens()))

    explicit = FinetNode(make_account(
        "multiexplicit", transport_mode=TRANSPORT_DHT, multi_network=True,
        active_networks=[TRANSPORT_CONNECTIONS, TRANSPORT_SERVER],
        own_server="tcp://server.example:9400",
    ), port=0)
    check("an explicit list scopes the node to exactly those networks",
          explicit.network_tokens() == [
              TRANSPORT_DHT, TRANSPORT_CONNECTIONS, TRANSPORT_SERVER,
          ], str(explicit.network_tokens()))
    check("an explicit list leaves an unconfigured bootstrap out",
          TRANSPORT_BOOTSTRAP not in explicit._active_scopes())

    explicit.set_active_networks([TRANSPORT_BOOTSTRAP])
    check("replacing the extra list rebuilds the scope",
          explicit.network_tokens() == [TRANSPORT_DHT, TRANSPORT_BOOTSTRAP],
          str(explicit.network_tokens()))
    explicit.set_active_networks([], multi=False)
    check("removing every extra returns to the selected method",
          explicit.network_tokens() == [TRANSPORT_DHT]
          and explicit.multi_network is False,
          str(explicit.network_tokens()))

    conn_multi = FinetNode(make_account(
        "connmulti", transport_mode=TRANSPORT_CONNECTIONS, multi_network=True,
        active_networks=[TRANSPORT_SERVER], own_server="tcp://server.example:9400",
    ), port=0)
    check("Fi.Connections keeps its DHT base when extras are added",
          {TRANSPORT_DHT, TRANSPORT_CONNECTIONS} <= conn_multi._active_scopes()
          and TRANSPORT_SERVER in conn_multi._active_scopes(),
          str(conn_multi._active_scopes()))


def test_extra_dht_servers() -> None:
    print("\n-- multiple DHT servers --")
    account = make_account("multidht", transport_mode=TRANSPORT_DHT)
    node = FinetNode(account, port=0)

    node.set_dht_network(DHT_NETWORK_MAINLINE)
    node.set_dht_servers(["dht.example.net:6881", "dht.example.net:6881", "10.0.0.5:6882"])
    check("extras are deduplicated", node._dht_routers() == [
        "dht.example.net:6881", "10.0.0.5:6882",
    ], str(node._dht_routers()))

    custom = ["custom.example.net:6881"]
    node.set_dht_network(DHT_NETWORK_CUSTOM, custom)
    routers = node._dht_routers()
    check("custom network routers are kept", "custom.example.net:6881" in routers)
    check("extra servers are added to the custom list",
          "dht.example.net:6881" in routers and "10.0.0.5:6882" in routers)
    check("the status snapshot lists the extra servers",
          node.network_status()["dht_servers"] == ["dht.example.net:6881", "10.0.0.5:6882"],
          str(node.network_status()["dht_servers"]))

    node.set_dht_network(DHT_NETWORK_MAINLINE)
    node.set_dht_servers([])
    check("clearing extras restores the Mainline defaults", node._dht_routers() == [])


def test_badges() -> None:
    print("\n-- network names next to chats and rooms --")
    single = make_account("single", transport_mode=TRANSPORT_DHT)
    multi = make_account(
        "multi", transport_mode=TRANSPORT_DHT, multi_network=True,
        bootstrap_peers=["tcp://bootstrap.example:9400"],
    )
    check("a single-network account shows no badge", network_badge(single) == "")
    check("a multi-network account names its networks",
          network_badge(multi) != "", network_badge(multi))
    check("the account tokens match the live scope order",
          account_tokens(multi) == [TRANSPORT_DHT, TRANSPORT_BOOTSTRAP, TRANSPORT_CONNECTIONS],
          str(account_tokens(multi)))
    explicit = make_account(
        "multiexplicitbadge", transport_mode=TRANSPORT_AUTO, multi_network=True,
        active_networks=[TRANSPORT_SERVER], own_server="tcp://server.example:9400",
    )
    check("an explicit list drives the badge tokens",
          account_tokens(explicit) == [TRANSPORT_DHT, TRANSPORT_SERVER],
          str(account_tokens(explicit)))
    check("an explicit list also drives the badge text",
          network_badge(explicit) == scope_label([TRANSPORT_DHT, TRANSPORT_SERVER]),
          network_badge(explicit))
    check("a room joined through one network is labelled with it",
          network_badge(multi, ["bootstrap"]) == T("conn_mode_bootstrap"),
          network_badge(multi, ["bootstrap"]))
    check("scope labels join the translated names",
          scope_label([TRANSPORT_DHT, TRANSPORT_SERVER])
          == f"{T('conn_mode_dht')} + {T('conn_mode_server')}")


def test_ui() -> None:
    print("\n-- network settings: automatic detection and several networks --")
    from finet.core import account as account_mod
    from finet.ui.network_settings import NetworkSettingsTab

    qt_app()
    original_users = account_mod.USERS_DIR
    with tempfile.TemporaryDirectory() as tmp:
        account_mod.USERS_DIR = Path(tmp)
        try:
            seen_transport: list[str] = []
            seen_networks: list[tuple[list[str], bool]] = []
            seen_servers: list[list[str]] = []
            account = make_account("uiauto", transport_mode=TRANSPORT_DHT)
            tab = NetworkSettingsTab(
                account, "pw",
                on_transport_changed=lambda mode, _peers, _server: seen_transport.append(mode),
                on_active_networks_changed=lambda nets, multi: seen_networks.append(
                    (list(nets), bool(multi))
                ),
                on_dht_servers_changed=lambda servers: seen_servers.append(list(servers)),
            )
            check("the automatic method has its own chooser button",
                  TRANSPORT_AUTO in tab.choose_buttons)
            check("the automatic chooser button is labelled",
                  bool(tab.choose_buttons[TRANSPORT_AUTO].text().strip())
                  and "net_choose_auto" not in tab.choose_buttons[TRANSPORT_AUTO].text())

            tab._choose(TRANSPORT_AUTO)
            check("choosing automatic detection is applied",
                  account.transport_mode == TRANSPORT_AUTO and seen_transport[-1] == TRANSPORT_AUTO)
            check("the automatic chooser keeps its settings visible",
                  not tab.auto_box.isHidden())
            check("the automatic chooser keeps the DHT router settings visible",
                  not tab.dht_box.isHidden())
            check("the title names automatic detection",
                  T("conn_mode_auto") in tab.title.text(), tab.title.text())
            check("the picker no longer hides the settings page",
                  tab.stack.currentWidget() is tab.panel)
            check("automatic detection offers the quick setup",
                  not tab.quick_box.isHidden())
            check("only the chosen method's blocks are shown",
                  tab.bootstrap_box.isHidden()
                  and tab.connections_box.isHidden()
                  and tab.server_box.isHidden())

            combo = tab.quick_add_combo
            combo.setCurrentIndex(combo.findData(TRANSPORT_CONNECTIONS))
            tab._on_network_add()
            check("adding Fi.Connections is applied",
                  seen_networks[-1] == ([TRANSPORT_CONNECTIONS], True),
                  str(seen_networks[-1]))
            check("the added network is saved on the account",
                  account.active_networks == [TRANSPORT_CONNECTIONS]
                  and account.multi_network is True,
                  str(account.active_networks))
            check("the added network's block appears",
                  not tab.connections_box.isHidden())
            check("the title announces several networks",
                  T("net_multi_suffix") in tab.title.text(), tab.title.text())
            check("the active network has its own row",
                  not tab.quick_rows[TRANSPORT_CONNECTIONS]["row"].isHidden()
                  and tab.quick_rows[TRANSPORT_CONNECTIONS]["state"].text() == "",
                  tab.quick_rows[TRANSPORT_CONNECTIONS]["state"].text())
            check("the primary network cannot be removed",
                  tab.quick_rows[TRANSPORT_DHT]["remove"].isHidden())

            combo.setCurrentIndex(combo.findData(TRANSPORT_SERVER))
            tab._on_network_add()
            check("adding a server keeps both extras",
                  account.active_networks == [TRANSPORT_CONNECTIONS, TRANSPORT_SERVER],
                  str(account.active_networks))
            check("an unconfigured server is called out",
                  tab.quick_rows[TRANSPORT_SERVER]["state"].text()
                  == T("net_network_unconfigured"),
                  tab.quick_rows[TRANSPORT_SERVER]["state"].text())
            check("the server block appears with the extra",
                  not tab.server_box.isHidden())

            combo.setCurrentIndex(combo.findData(TRANSPORT_BOOTSTRAP))
            tab._on_network_add()
            check("a bootstrap group can be added too",
                  account.active_networks == [
                      TRANSPORT_BOOTSTRAP, TRANSPORT_CONNECTIONS, TRANSPORT_SERVER,
                  ], str(account.active_networks))
            check("every network added leaves no add choice",
                  tab.quick_all_added.isVisibleTo(tab.quick_box)
                  and tab.btn_network_add.isHidden())

            tab._remove_network(TRANSPORT_CONNECTIONS)
            check("removing Fi.Connections is applied",
                  seen_networks[-1][0] == [TRANSPORT_BOOTSTRAP, TRANSPORT_SERVER]
                  and account.multi_network is True,
                  str(seen_networks[-1]))
            check("the removed network's block disappears",
                  tab.connections_box.isHidden())
            check("the removed network returns to the add list",
                  tab.quick_add_combo.findData(TRANSPORT_CONNECTIONS) >= 0,
                  str(tab.quick_add_combo.count()))

            tab._remove_network(TRANSPORT_SERVER)
            tab._remove_network(TRANSPORT_BOOTSTRAP)
            check("removing every extra turns several networks off",
                  seen_networks[-1] == ([], False) and account.multi_network is False,
                  str(seen_networks[-1]))
            check("the title drops the several-networks suffix",
                  T("net_multi_suffix") not in tab.title.text(), tab.title.text())

            tab._choose(TRANSPORT_BOOTSTRAP)
            check("choosing bootstrap hides every other method's blocks",
                  tab.quick_box.isHidden() and tab.dht_box.isHidden()
                  and tab.auto_box.isHidden() and tab.connections_box.isHidden()
                  and tab.server_box.isHidden() and not tab.bootstrap_box.isHidden())
            tab._choose(TRANSPORT_DHT)
            check("switching back to Mainline restores the quick setup",
                  not tab.quick_box.isHidden() and not tab.dht_box.isHidden()
                  and tab.bootstrap_box.isHidden() and tab.connections_box.isHidden())

            tab.dht_server_input.setText("dht.example.net:6881")
            tab._add_dht_server()
            tab.dht_server_input.setText("10.0.0.5:6882")
            tab._add_dht_server()
            tab.dht_server_input.setText("10.0.0.5:6882")
            tab._add_dht_server()
            check("extra DHT servers are accepted once",
                  seen_servers[-1] == ["dht.example.net:6881", "10.0.0.5:6882"],
                  str(seen_servers[-1]))
            check("the extra servers are saved on the account",
                  account.dht_servers == ["dht.example.net:6881", "10.0.0.5:6882"])
            tab.dht_server_input.setText("not a host")
            tab._add_dht_server()
            check("an address with spaces is rejected",
                  len(tab._dht_server_values()) == 2, str(tab._dht_server_values()))
            tab.dht_server_input.setText("host:99999")
            tab._add_dht_server()
            check("an impossible port is rejected",
                  len(tab._dht_server_values()) == 2, str(tab._dht_server_values()))

            tab.apply_status({
                "mode": TRANSPORT_AUTO,
                "network_methods": [TRANSPORT_DHT, TRANSPORT_CONNECTIONS],
                "dht": {
                    "auto": True,
                    "auto_best": "fast.example:6882",
                    "auto_probes": {"fast.example:6882": 35.0, "slow.example:6881": 240.0},
                },
            })
            check("the measured best router is shown",
                  "fast.example:6882" in tab.auto_best_label.text(), tab.auto_best_label.text())
            check("the measurement tooltip lists every router",
                  "slow.example:6881" in tab.auto_best_label.toolTip(),
                  tab.auto_best_label.toolTip())

            tab.dht_servers_list.setCurrentRow(0)
            tab._remove_dht_server()
            check("removing an extra server is applied",
                  seen_servers[-1] == ["10.0.0.5:6882"], str(seen_servers[-1]))
            check("the removal is saved on the account",
                  account.dht_servers == ["10.0.0.5:6882"])
        finally:
            account_mod.USERS_DIR = original_users


def main() -> int:
    test_account_persistence()
    test_auto_router_selection()
    test_auto_scope()
    test_multi_network_scopes()
    test_extra_dht_servers()
    test_badges()
    test_ui()

    passed = sum(1 for _label, ok in checks if ok)
    print(f"\n{passed}/{len(checks)} checks passed")
    print("RESULT:", "PASS" if passed == len(checks) else "FAIL")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
