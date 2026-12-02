"""Names of the discovery methods currently in use, for room badges.

A node can run one method or, with «use several networks», all of them at
once.  The labels here are the same tokens the network thread reports, so the
UI never has to guess from a mode string whether BayEvery arrived through the
public DHT, a bootstrap group, a Fi.Connections overlay or the user's server.
"""
from __future__ import annotations

from finet.core.config import (
    TRANSPORT_AUTO,
    TRANSPORT_BOOTSTRAP,
    TRANSPORT_CONNECTIONS,
    TRANSPORT_DHT,
    TRANSPORT_SERVER,
)
from finet.ui.i18n import T


def _base_tokens(mode: str) -> list[str]:
    if mode == TRANSPORT_AUTO:
        return [TRANSPORT_DHT]
    if mode == TRANSPORT_CONNECTIONS:
        return [TRANSPORT_DHT, TRANSPORT_CONNECTIONS]
    return [mode]


def account_tokens(account) -> list[str]:
    """Discovery methods as configured on the account."""
    mode = str(getattr(account, "transport_mode", "") or TRANSPORT_DHT).lower()
    if mode not in (
        TRANSPORT_AUTO, TRANSPORT_DHT, TRANSPORT_BOOTSTRAP,
        TRANSPORT_CONNECTIONS, TRANSPORT_SERVER,
    ):
        mode = TRANSPORT_DHT
    if not bool(getattr(account, "multi_network", False)):
        return [mode]
    active = getattr(account, "active_networks", None)
    if active is None:
        # Legacy account: the old union, with optional methods counted only
        # when they are actually configured.
        scopes = {TRANSPORT_DHT, TRANSPORT_CONNECTIONS}
        if getattr(account, "bootstrap_peers", None):
            scopes.add(TRANSPORT_BOOTSTRAP)
        if getattr(account, "own_server", ""):
            scopes.add(TRANSPORT_SERVER)
    else:
        scopes = set(_base_tokens(mode)) | set(active)
    tokens = [
        token for token in (
            TRANSPORT_DHT, TRANSPORT_BOOTSTRAP, TRANSPORT_CONNECTIONS, TRANSPORT_SERVER,
        ) if token in scopes
    ]
    return tokens or [mode]


def scope_label(tokens) -> str:
    """Translate a list of method tokens into one readable line."""
    names = [T(f"conn_mode_{token}") for token in (tokens or []) if token]
    return " + ".join(names)


def network_badge(account, tokens=None) -> str:
    """The method name to show next to a chat or room, or "" when not needed.

    Badges only appear with «use several networks»: with a single method every
    row would repeat the same value the panel already shows at the top.
    """
    if not bool(getattr(account, "multi_network", False)):
        return ""
    return scope_label(tokens or account_tokens(account))
