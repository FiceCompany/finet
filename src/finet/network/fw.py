"""Windows firewall coverage for every port Fi.Net listens on.

Windows Firewall silently drops unsolicited inbound packets.  That single
fact produced the two loudest reports at once: "users cannot see each other"
(LAN discovery beacons on UDP 9401 and inbound node dials on TCP 9400 never
arrive) and "the Drop link works only on the device that created it" (the
share port is unreachable from the phone).  Every other machine looks broken
while this one works, because loopback is never filtered.

Rules are per *port*, not per program: the program path differs between a
source run (python.exe), an installed exe and a portable build, while the
ports are the contract other devices dial.  ``profile=any`` is mandatory —
Windows labels unfamiliar Wi-Fi as Public, and a Private-only rule matches
nothing there.

One elevation covers every rule at once: a UAC prompt per port is how a user
ends up declining the third prompt and staying invisible.  Existing rules are
*repaired* rather than duplicated (a stale "Private only" rule from an older
build is set to every profile), and the result is verified through PowerShell
— never by parsing localised ``netsh`` output.
"""
from __future__ import annotations

import logging
import subprocess
import sys
import threading
from typing import Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("finet.firewall")

PROGRAM_RULE = "Fi.Net program"


def program_path() -> str:
    """The packaged executable, or ``""`` when running from source.

    Port rules cover the node (TCP) and LAN discovery (UDP), but the Mainline
    DHT socket and the NAT-punch sockets bind *random* UDP ports.  Without a
    rule for the program itself Windows drops every DHT reply, so the node
    never learns about anybody outside the local network.  Each new build lives
    at a new path, so the old per-program rule from earlier builds never
    matches it.
    """
    if not (getattr(sys, "frozen", False) or "__compiled__" in globals()):
        return ""
    import os

    exe = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
    if not exe.lower().endswith(".exe"):
        exe = os.path.abspath(sys.executable)
    return exe if exe.lower().endswith(".exe") and os.path.isfile(exe) else ""


def _ps_str(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"

#: The ports other devices dial: the node (TCP), LAN discovery and NAT punch
#: (UDP), and the Drop web handover range (TCP).  Built from the same
#: constants the sockets bind, so the rules cannot drift from the listeners.
def listen_rules() -> List[Tuple[int, str]]:
    from finet.core.config import (
        DEFAULT_TCP_PORT,
        DEFAULT_UDP_DISCOVERY_PORT,
    )
    from finet.network.webshare import DROP_WEB_PORT, DROP_WEB_PORT_SPAN

    rules: List[Tuple[int, str]] = [
        (int(DEFAULT_TCP_PORT), "TCP"),
        (int(DEFAULT_UDP_DISCOVERY_PORT), "UDP"),
    ]
    rules.extend(
        (int(DROP_WEB_PORT) + offset, "TCP") for offset in range(int(DROP_WEB_PORT_SPAN))
    )
    return rules


def rule_name(port: int, proto: str) -> str:
    return f"Fi.Net {proto} {int(port)}"


def _ps_enum(rules: Sequence[Tuple[int, str]]) -> str:
    items = ", ".join(f"@{{p={int(p)};t='{t}'}}" for p, t in rules)
    return f"@({items})"


def probe_script(rules: Sequence[Tuple[int, str]], program: str = "") -> str:
    """PowerShell that exits 0 only when *every* rule is active on every profile.

    Localised ``netsh`` output is unreadable across languages, so the proof is
    the rule objects' own fields (``Enabled``/``Action``/``Direction``/
    ``Profile``).  A Domain-Private-only rule counts as *missing*: on a Public
    network it matches nothing, which is exactly "works on my machine only".
    """
    return (
        "$ErrorActionPreference='SilentlyContinue';"
        f"$want={_ps_enum(rules)};"
        "foreach($w in $want){"
        " $found=$false;"
        " foreach($x in (Get-NetFirewallRule -DisplayName (\"Fi.Net {0} {1}\" -f $w.t,$w.p))){"
        "  if($x.Enabled -ne 'True' -or $x.Action -ne 'Allow' -or $x.Direction -ne 'Inbound'){continue}"
        "  $pf=Get-NetFirewallPortFilter -AssociatedNetFirewallRule $x;"
        "  if(@($pf.LocalPort) -notcontains $w.p){continue}"
        "  $prof=[string]$x.Profile;"
        "  if($prof -match 'Any'){$found=$true;break}"
        "  if($prof -match 'Domain' -and $prof -match 'Private' -and $prof -match 'Public'){$found=$true;break}"
        " }"
        " if(-not $found){exit 1}"
        "}"
        + (
            f"$prog={_ps_str(program)};$ok=$false;"
            f"foreach($x in (Get-NetFirewallRule -DisplayName '{PROGRAM_RULE}')){{"
            " $af=Get-NetFirewallApplicationFilter -AssociatedNetFirewallRule $x;"
            " if($x.Enabled -eq 'True' -and $x.Action -eq 'Allow' -and $x.Direction -eq 'Inbound'"
            "  -and $af.Program -eq $prog){$ok=$true}"
            "}"
            "if(-not $ok){exit 1}"
            if program
            else ""
        )
        + "exit 0"
    )


def repair_script(rules: Sequence[Tuple[int, str]], program: str = "") -> str:
    """PowerShell that adds missing rules and repairs stale ones — no duplicates.

    An existing rule is *set* to the all-profile allow instead of being added
    again: repeated adds are how one machine ended up with 33 copies of the
    same drop rule, and a stale Private-only rule from an older build is the
    one that must be fixed rather than shadowed.
    """
    return (
        "$ErrorActionPreference='SilentlyContinue';"
        f"$want={_ps_enum(rules)};"
        "foreach($w in $want){"
        " $name=\"Fi.Net {0} {1}\" -f $w.t,$w.p;"
        " $x=Get-NetFirewallRule -DisplayName $name -ErrorAction SilentlyContinue;"
        " if($x){"
        "  Set-NetFirewallRule -DisplayName $name -Enabled True -Action Allow "
        "   -Direction Inbound -Profile Any | Out-Null"
        " } else {"
        "  New-NetFirewallRule -DisplayName $name -Direction Inbound -Action Allow "
        "   -Protocol $w.t -LocalPort $w.p -Profile Any | Out-Null"
        " }"
        "}"
        # Older builds added a rule on every publish: one machine collected
        # 69 copies of "Fi.Drop web 9410".  Collapse them to one working rule
        # per name so the firewall does not grow forever, and never prompt for
        # this cleanup: it only happens inside an already-elevated repair.
        "$legacy=Get-NetFirewallRule -DisplayName 'Fi.Drop web *' -ErrorAction SilentlyContinue;"
        "$legacy | Group-Object DisplayName | ForEach-Object {"
        " if($_.Count -gt 1){ $_.Group | Select-Object -Skip 1 | Remove-NetFirewallRule -ErrorAction SilentlyContinue }"
        " Set-NetFirewallRule -DisplayName $_.Name -Enabled True -Action Allow "
        "  -Direction Inbound -Profile Any -ErrorAction SilentlyContinue"
        "}"
        + (
            f"$prog={_ps_str(program)};"
            f"Get-NetFirewallRule -DisplayName '{PROGRAM_RULE}' -ErrorAction SilentlyContinue "
            "| Remove-NetFirewallRule -ErrorAction SilentlyContinue;"
            f"New-NetFirewallRule -DisplayName '{PROGRAM_RULE}' -Direction Inbound "
            "-Action Allow -Program $prog -Profile Any | Out-Null;"
            if program
            else ""
        )
        + "exit 0"
    )


def _run_powershell(script: str, timeout: float) -> bool:
    try:
        done = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            timeout=timeout,
        )
        return done.returncode == 0
    except Exception:  # noqa: BLE001 - probe/repair failures are answers, not crashes
        logger.debug("firewall powershell step failed", exc_info=True)
        return False


def rules_active(rules: Optional[Sequence[Tuple[int, str]]] = None) -> bool:
    """True when every listener is reachable from other devices right now."""
    if sys.platform != "win32":
        return False
    return _run_powershell(probe_script(rules or listen_rules(), program_path()), 25.0)


def repair_rules(rules: Optional[Sequence[Tuple[int, str]]] = None) -> bool:
    """Add/repair the rules in one elevated PowerShell — one UAC prompt."""
    if sys.platform != "win32":
        return False
    script = repair_script(rules or listen_rules(), program_path())
    elevated = (
        "$p=Join-Path ([IO.Path]::GetTempPath()) ('finet-fw-' + [guid]::NewGuid().ToString('N') + '.ps1');"
        f"Set-Content -Path $p -Value @'\n{script}\n'@;"
        "Start-Process -FilePath powershell "
        "-ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File',$p "
        "-Verb RunAs -WindowStyle Hidden -Wait;"
        "Remove-Item $p -ErrorAction SilentlyContinue"
    )
    return _run_powershell(elevated, 120.0)


#: Ports this run already proved reachable.  The Drop share asks this instead
#: of paying a PowerShell probe on the GUI thread, and a positive answer is
#: also what stops it from adding yet another duplicate rule.
_verified: Dict[Tuple[int, str], bool] = {}
_verified_lock = threading.Lock()


def _remember(rules: Sequence[Tuple[int, str]], ok: bool) -> None:
    if not ok:
        return
    with _verified_lock:
        for port, proto in rules:
            _verified[(int(port), str(proto).upper())] = True


def port_cached(port: int, proto: str = "TCP") -> bool:
    """True only when this run has already proved *that* port reachable."""
    with _verified_lock:
        return bool(_verified.get((int(port), str(proto).upper())))


def port_allowed(port: int, proto: str = "TCP", timeout: float = 20.0) -> bool:
    """Probe one port (about a second); a positive answer is remembered."""
    key = (int(port), str(proto).upper())
    if port_cached(*key):
        return True
    if sys.platform != "win32":
        return False
    ok = _run_powershell(probe_script([key]), timeout)
    _remember([key], ok)
    return ok


def ensure_port(port: int, proto: str = "TCP") -> bool:
    """Open one port, asking for elevation only when the probe says it is shut.

    The whole listener range is normally opened once at startup, so this is the
    fallback for a port outside it or a startup repair the user declined.
    """
    key = (int(port), str(proto).upper())
    if port_allowed(*key):
        return True
    repair_rules([key])
    ok = _run_powershell(probe_script([key]), 20.0)
    _remember([key], ok)
    return ok


def ensure_inbound(rules: Optional[Sequence[Tuple[int, str]]] = None) -> bool:
    """Make every Fi.Net port reachable, escalating once if the OS insists.

    Order: probe, try the plain (already-elevated) repair, probe again, and
    only then raise the single UAC prompt that opens all of them.  A declined
    prompt is a legitimate answer — the honest status panels and their manual
    button stay available.
    """
    wanted = list(rules or listen_rules())
    if sys.platform != "win32":
        return False
    if rules_active(wanted):
        _remember(wanted, True)
        return True
    return _ensure_inbound_steps(wanted)


def _plain_repair(rules: Sequence[Tuple[int, str]]) -> bool:
    """netsh repair without elevation (works when the run is elevated)."""
    if sys.platform != "win32":
        return False
    ok = True
    for port, proto in rules:
        name = rule_name(port, proto)
        args = [
            "netsh", "advfirewall", "firewall", "add", "rule", f"name={name}",
            "dir=in", "action=allow", f"protocol={proto}", f"localport={port}",
            "profile=any",
        ]
        try:
            done = subprocess.run(args, capture_output=True, timeout=8)
            ok = ok and done.returncode == 0
        except Exception:  # noqa: BLE001
            ok = False
    program = program_path()
    if program:
        try:
            subprocess.run(
                ["netsh", "advfirewall", "firewall", "delete", "rule", f"name={PROGRAM_RULE}"],
                capture_output=True, timeout=8,
            )
            done = subprocess.run(
                ["netsh", "advfirewall", "firewall", "add", "rule", f"name={PROGRAM_RULE}",
                 "dir=in", "action=allow", f"program={program}", "profile=any"],
                capture_output=True, timeout=8,
            )
            ok = ok and done.returncode == 0
        except Exception:  # noqa: BLE001
            ok = False
    return ok


def _ensure_inbound_steps(wanted: List[Tuple[int, str]]) -> bool:
    _plain_repair(wanted)
    if rules_active(wanted):
        _remember(wanted, True)
        logger.info("Fi.Net firewall rules are active for %d listeners", len(wanted))
        return True
    logger.info("Asking Windows (one prompt) to allow Fi.Net on %d ports", len(wanted))
    repair_rules(wanted)
    active = rules_active(wanted)
    _remember(wanted, active)
    if active:
        logger.info("Fi.Net firewall rules are now active")
    else:
        logger.warning(
            "Fi.Net is still not reachable from other devices "
            "(firewall rules missing or the prompt was declined)"
        )
    return active


def ensure_inbound_async(on_done: Optional[Callable[[bool], None]] = None) -> None:
    """Run :func:`ensure_inbound` off-thread; never block the network loop.

    The elevated call can wait on a UAC dialog for a minute.  Everything that
    touches the network runs on one asyncio loop, so this must be a worker.
    """
    def work() -> None:
        try:
            result = ensure_inbound()
        except Exception:  # noqa: BLE001 - a firewall hiccup must not crash startup
            logger.debug("firewall ensure failed", exc_info=True)
            result = False
        if on_done is not None:
            try:
                on_done(result)
            except Exception:  # noqa: BLE001
                logger.debug("firewall on_done failed", exc_info=True)

    threading.Thread(target=work, name="finet-firewall", daemon=True).start()