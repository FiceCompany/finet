"""libp2p removed — Module 3 uses native FinetNode TCP mesh only."""
from __future__ import annotations

LIBP2P_AVAILABLE = False


def try_import_libp2p() -> bool:
    return False


async def create_libp2p_host(listen_port: int = 0):
    return None


def libp2p_status() -> str:
    return "finet-tcp-mesh"
