"""Temporary diagnostic: show what the DHT-advertised endpoints really answer."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from finet.network.protocols import write_packet
from wan_probe import make_account

from finet.network.node import FinetNode


async def probe(host: str, port: int, hello: dict, label: str) -> None:
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=6)
    except Exception as exc:
        print(f"{label} {host}:{port} connect failed: {type(exc).__name__}: {exc}", flush=True)
        return
    try:
        await asyncio.wait_for(write_packet(writer, hello), timeout=5)
        try:
            data = await asyncio.wait_for(reader.read(8192), timeout=6)
        except asyncio.TimeoutError:
            data = b""
        print(f"{label} {host}:{port} answer {len(data)} bytes: {data[:500]!r}", flush=True)
        if len(data) >= 4:
            body = data[4:]
            try:
                parsed = json.loads(body.decode("utf-8"))
                print(f"{label} JSON keys={sorted(parsed)}", flush=True)
                if isinstance(parsed, dict):
                    print(
                        f"{label} type={parsed.get('type')} v={parsed.get('v')} "
                        f"nid={str(parsed.get('profile', {}).get('nid', ''))[:16]}",
                        flush=True,
                    )
            except Exception:
                pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def main() -> None:
    node = FinetNode(make_account(f"inspect-{time.time_ns()}"), port=0)
    await node.start()
    try:
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and not node._recent_dht_peers:
            await asyncio.sleep(2)
        targets = sorted(node._recent_dht_peers)
        print(f"targets={targets}", flush=True)
        own = set(node._own_tcp_endpoints())
        print(f"own={sorted(own)}", flush=True)
        legacy = node._hello({}, current_sig=False)
        current = node._hello({}, current_sig=True)
        for host, port in targets:
            if (host, port) in own:
                print(f"skip own {host}:{port}", flush=True)
                continue
            await probe(host, port, legacy, "legacy")
            await probe(host, port, current, "current")
    finally:
        await node.stop()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())
