"""Windows firewall coverage: one elevation, every listener, every profile.

The two loudest user reports shared one root cause: Windows Firewall silently
drops unsolicited inbound packets, so LAN discovery never arrived ("users
cannot see each other") and the Drop link died at the phone ("works only where
it was created").  These checks pin the fix: the rule set covers the node, the
discovery/punch port and the whole drop web range; the probe judges by rule
fields (never localised netsh text); stale Private-only rules are repaired,
not duplicated; and the elevated step is a single prompt for everything.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_firewall_ports.py
"""
from __future__ import annotations

import os
import sys
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, HERE)

os.environ.setdefault("PYTHONIOENCODING", "utf-8")

from finet.core.config import (  # noqa: E402
    DEFAULT_TCP_PORT,
    DEFAULT_UDP_DISCOVERY_PORT,
)
from finet.network import fw  # noqa: E402
from finet.network.webshare import DROP_WEB_PORT, DROP_WEB_PORT_SPAN  # noqa: E402

cond = True


def check(ok: bool, message: str, detail: object = "") -> None:
    global cond
    print(("  ok   " if ok else "  FAIL ") + message + (f"  [{detail}]" if detail and not ok else ""))
    if not ok:
        cond = False


def test_rule_set() -> None:
    print("the rule set covers every listener")
    rules = fw.listen_rules()
    check((DEFAULT_TCP_PORT, "TCP") in rules, "the node's TCP port is covered", str(rules))
    check((DEFAULT_UDP_DISCOVERY_PORT, "UDP") in rules,
          "LAN discovery and NAT punch (UDP) are covered", str(rules))
    web = {(p, t) for p, t in rules}
    for offset in range(DROP_WEB_PORT_SPAN):
        check((DROP_WEB_PORT + offset, "TCP") in web,
              f"drop web port {DROP_WEB_PORT + offset} is covered")
    check(len(rules) == len(set(rules)), "no duplicate rules", str(rules))
    check(fw.rule_name(9400, "TCP") == "Fi.Net TCP 9400",
          "rule names are stable and language-independent", fw.rule_name(9400, "TCP"))


def test_scripts() -> None:
    print("probe and repair scripts")
    rules = fw.listen_rules()
    probe = fw.probe_script(rules)
    check("Get-NetFirewallRule" in probe and "exit 1" in probe,
          "the probe reads rule objects, not localised netsh text")
    check("'Any'" in probe and "Public" in probe,
          "and only an every-profile rule counts as active")
    check('"Fi.Net {0} {1}"' in probe,
          "the probe matches the stable rule names (Fi.Net TCP/UDP <port>)")
    repair = fw.repair_script(rules)
    check("Set-NetFirewallRule" in repair and "New-NetFirewallRule" in repair,
          "existing rules are repaired and missing ones added — never duplicated")
    check("-Profile Any" in repair, "and everything lands on every profile",
          repair[:120])
    for port, proto in rules:
        check(f"$w.p -eq {port}" in probe or f"p={port}" in probe,
              f"port {port} ({proto}) appears in the probe", port)


def test_ensure_flow() -> None:
    print("ensure_inbound escalates exactly once")
    calls: list = []

    def fake_probe(script: str, timeout: float) -> bool:
        calls.append("probe")
        # Probe 1: nothing active.  Probe 2 (after the plain repair): still
        # nothing.  Probe 3 (after the elevated repair): active.
        return calls.count("probe") >= 3

    # repair_rules is mocked with the rest: a live test must never raise UAC.
    with mock.patch.object(fw.sys, "platform", "win32"), \
            mock.patch.object(fw, "_run_powershell", side_effect=fake_probe), \
            mock.patch.object(fw, "_plain_repair", side_effect=lambda rules: calls.append("plain") or True), \
            mock.patch.object(fw, "repair_rules", side_effect=lambda rules: calls.append("repair") or True):
        result = fw.ensure_inbound()
    check(result is True, "the flow ends with active rules", str(result))
    check(calls.count("plain") == 1, "the plain (already-elevated) path is tried once", str(calls))
    check(calls.count("repair") == 1, "exactly one elevated repair round for the whole set", str(calls))

    # Already-active rules: no repair, no prompt at all.
    calls.clear()
    with mock.patch.object(fw.sys, "platform", "win32"), \
            mock.patch.object(fw, "_run_powershell", side_effect=lambda s, t: True), \
            mock.patch.object(fw, "_plain_repair", side_effect=lambda rules: calls.append("plain")), \
            mock.patch.object(fw, "repair_rules", side_effect=lambda rules: calls.append("repair")):
        result = fw.ensure_inbound()
    check(result is True and not calls,
          "when every rule is active nothing is touched", str(calls))

    # Declined prompt: honest False, no crash.
    with mock.patch.object(fw.sys, "platform", "win32"), \
            mock.patch.object(fw, "rules_active", side_effect=[False, False, False]), \
            mock.patch.object(fw, "_plain_repair", return_value=True), \
            mock.patch.object(fw, "repair_rules", return_value=True):
        result = fw.ensure_inbound()
    check(result is False, "a declined prompt is reported honestly", str(result))

    with mock.patch.object(fw.sys, "platform", "darwin"):
        check(fw.ensure_inbound() is False, "other platforms answer politely")


def test_async_wrapper() -> None:
    print("the async wrapper never blocks")
    import threading
    import time as _time

    done: list = []
    entered = threading.Event()

    def slow_ensure(rules=None):
        entered.set()
        _time.sleep(0.2)
        return True

    with mock.patch.object(fw, "ensure_inbound", side_effect=slow_ensure):
        start = _time.perf_counter()
        fw.ensure_inbound_async(on_done=done.append)
        elapsed = _time.perf_counter() - start
    check(elapsed < 0.1, "the caller returns immediately", round(elapsed, 3))
    deadline = _time.perf_counter() + 3.0
    while _time.perf_counter() < deadline and not done:
        _time.sleep(0.02)
    check(done == [True], "and the worker reports back", str(done))


def main() -> None:
    test_rule_set()
    test_scripts()
    test_ensure_flow()
    test_async_wrapper()
    print()
    print("RESULT: " + ("PASS" if cond else "FAIL"))
    if not cond:
        sys.exit(1)


if __name__ == "__main__":
    main()
