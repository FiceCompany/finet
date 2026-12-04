"""Security regression tests for untrusted-input handling.

Every case here corresponds to a real attack path reachable from the network:
a peer controls the transfer id, the file name, the attachment id and the DHT
records, so all of them must be treated as hostile.
"""
from __future__ import annotations

import base64
import hashlib
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.core.account import Account
from finet.core.e2ee import public_key_b64
from finet.core.identity import (
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.core.config import DATA_ROOT, resolve_downloads_dir
from finet.network.dht import MAX_CLOCK_SKEW, MAX_ENTRIES, MAX_MERGE_ITEMS, DHTStore
from finet.network.mainline_dht import bdecode
from finet.services.server_service import ServerService, _from_host
from finet.services.t2t_service import T2TService
from finet.storage.files import incoming_part_path, safe_filename, safe_token, unique_path
from finet.ui.attachments import attachment_id

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    suffix = f"  ({detail})" if detail else ""
    print(f"  [{'ok' if passed else 'FAIL'}] {label}{suffix}")


def make_account(name: str):
    seed, salt = generate_identity_seed(name, "#ffffff", "Verdana", "Verdana", "x")
    pub, priv = generate_peer_keypair_material(seed)
    account = Account(
        name=name, password_hash="x", password_salt=salt, color="#ffffff",
        n_font="Verdana", m_font="Verdana", nid=generate_nid(seed),
        linklocal=generate_linklocal(seed), identity_salt=salt,
        peer_pub=pub.hex(), peer_priv_enc=priv.hex(), snpid=generate_snpid(seed),
        ecdh_pub=public_key_b64(priv),
    )
    return account, priv


# ── filename sanitising ──────────────────────────────────────────────────────
def test_safe_filename() -> None:
    print("\n-- safe_filename --")
    cases = {
        "../../etc/passwd": "passwd",
        "..\\..\\evil.exe": "evil.exe",
        "C:\\Windows\\System32\\evil.exe": "evil.exe",
        "/etc/shadow": "shadow",
        "NUL": "_NUL",
        "nul.txt": "_nul.txt",
        "COM1": "_COM1",
        "lpt9.log": "_lpt9.log",
        "file.bin.": "file.bin",
        "  spaced  ": "spaced",
        "...": "file.bin",
        ".": "file.bin",
        "..": "file.bin",
        "": "file.bin",
        "normal photo.png": "normal photo.png",
    }
    for raw, expected in cases.items():
        got = safe_filename(raw)
        check(f"safe_filename({raw!r})", got == expected, f"got {got!r}")
    check("safe_filename(None)", safe_filename(None) == "file.bin")
    check("safe_filename length capped", len(safe_filename("a" * 500)) <= 200)
    check("safe_token strips separators", safe_token("../../evil") == "evil")
    check("safe_token(None) has fallback", safe_token(None) == "part")


# ── path containment ─────────────────────────────────────────────────────────
def test_path_containment() -> None:
    print("\n-- path containment --")
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        escaped = unique_path(base, "../../escape.txt")
        check("unique_path stays inside base", escaped.parent == base.resolve(), str(escaped))
        (base / "x.txt").write_text("a")
        second = unique_path(base, "x.txt")
        check("unique_path de-duplicates", second.name == "x_1.txt", second.name)

    part_a = incoming_part_path("../../evil")
    part_b = incoming_part_path("../../evil")
    check("incoming_part_path stays in temp", part_a.parent == DATA_ROOT / "temp", str(part_a))
    check("incoming_part_path is deterministic", part_a == part_b)
    check("incoming_part_path separates ids",
          incoming_part_path("a") != incoming_part_path("b"))
    check("incoming_part_path rejects traversal in name",
          ".." not in part_a.name and "/" not in part_a.name and "\\" not in part_a.name)


# ── Fi.t2t transfer path ─────────────────────────────────────────────────────
def test_t2t_transfer_containment() -> None:
    print("\n-- t2t transfer --")
    account, priv = make_account("VICTIM")
    with tempfile.TemporaryDirectory() as tmp:
        downloads = Path(tmp) / "downloads"
        account.downloads_dir = str(downloads)
        svc = T2TService(account, lambda cmd: None, None, private_material=priv)

        data = b"payload-bytes"
        payload = {
            "file_id": "../../../evil-id",
            "name": "../../../../pwned.exe",
            "total": len(data),
            "offset": 0,
            "data_b64": base64.b64encode(data).decode("ascii"),
            "chunk_sha256": hashlib.sha256(data).hexdigest(),
            "is_photo": False,
            "transport": "enet",
        }
        result = svc._assemble_file(payload, "peer-1")
        check("malicious transfer completes", result is not None and result.get("kind") == "file_done",
              str(result))
        if result and result.get("kind") == "file_done":
            written = Path(result["path"])
            check("file written inside downloads dir",
                  written.parent == downloads.resolve(), str(written))
            check("traversal stripped from file name", written.name == "pwned.exe", written.name)

        # Nothing may have been created outside the downloads directory.
        outside = [p.name for p in Path(tmp).iterdir() if p.name != "downloads"]
        check("no files escaped the downloads dir", outside == [], str(outside))

    # A partial file must never land outside the temp directory either.
    stray = [p.name for p in (DATA_ROOT / "temp").glob("*evil*")] if (DATA_ROOT / "temp").is_dir() else []
    check("no stray partial files", stray == [], str(stray))


def test_t2t_requires_e2ee() -> None:
    print("\n-- t2t encryption requirement --")
    account, priv = make_account("VICTIM")
    svc = T2TService(account, lambda cmd: None, None, private_material=priv)

    forged = {
        "protocol": "/finet/t2t/1.0.0",
        "action": "msg",
        "payload": {"text": "I am definitely the admin", "sender": {"name": "admin"}},
    }
    check("unencrypted msg dropped", svc.handle_packet("attacker", forged) is None)

    forged_file = {
        "protocol": "/finet/t2t/1.0.0",
        "action": "file_chunk",
        "payload": {"file_id": "x", "total": 1, "offset": 0, "data_b64": "YQ=="},
    }
    check("unencrypted file_chunk dropped", svc.handle_packet("attacker", forged_file) is None)

    # An e2ee blob that cannot be decrypted must not leak the plaintext fields.
    spoofed = {
        "protocol": "/finet/t2t/1.0.0",
        "action": "msg",
        "payload": {
            "text": "LEAKED-PLAINTEXT",
            "sender": {"name": "admin", "nid": "n" * 87},
            "e2ee": {"from_pub": "not-a-key", "nonce": "AAAA", "ct": "BBBB"},
        },
    }
    handled = svc.handle_packet("attacker", spoofed)
    check("undecryptable msg is dropped outright", handled is None, repr(handled))
    check("undecryptable msg does not leak plaintext", "LEAKED-PLAINTEXT" not in str(handled), repr(handled))

    # Presence is intentionally cleartext and must still be accepted.
    presence = {
        "protocol": "/finet/t2t/1.0.0",
        "action": "presence",
        "payload": {"status": "online", "sender": {"name": "peer", "nid": "a" * 87}},
    }
    check("cleartext presence accepted", svc.handle_packet("peer", presence) is not None)


# ── Fi.Servers host authority ────────────────────────────────────────────────
def test_server_host_authority() -> None:
    print("\n-- server host authority --")
    check("own room always accepted", _from_host({"is_host": True, "host_peer": "h"}, "stranger"))
    check("host accepted", _from_host({"host_peer": "h"}, "h"))
    check("stranger rejected", not _from_host({"host_peer": "h"}, "stranger"))
    check("unknown host id rejected", not _from_host({}, "stranger"))
    check("anonymous packet rejected", not _from_host({"host_peer": "h"}, ""))

    account, _priv = make_account("MEMBER")
    svc = ServerService(account, lambda cmd: None)
    svc.active["srv1"] = {"id": "srv1", "host_peer": "real-host", "is_host": False,
                          "config": {}, "history": [], "members": {}, "boards": {}}
    forged = {
        "protocol": "/finet/server/1.0.0",
        "action": "admin",
        "payload": {"server_id": "srv1", "config": {"chat_mode": "open"}},
    }
    check("forged admin from stranger ignored", svc.handle_packet("attacker", forged) is None)
    check("forged admin did not mutate state", svc.active["srv1"]["config"] == {})

    legit = {
        "protocol": "/finet/server/1.0.0",
        "action": "admin",
        "payload": {"server_id": "srv1", "config": {"chat_mode": "open"}, "name": "Renamed"},
    }
    handled = svc.handle_packet("real-host", legit)
    check("host admin applied", handled is not None and svc.active["srv1"]["config"]["chat_mode"] == "open")


# ── DHT store caps ───────────────────────────────────────────────────────────
def test_dht_caps() -> None:
    print("\n-- DHT store caps --")
    store = DHTStore()
    check("merge_gossip rejects non-list", store.merge_gossip("not a list") == 0)  # type: ignore[arg-type]

    merged = store.merge_gossip([
        {"key": f"/k/{i}", "value": {"i": i}, "ts": 1.0} for i in range(MAX_MERGE_ITEMS + 500)
    ])
    check("merge_gossip honours per-message cap", merged <= MAX_MERGE_ITEMS, f"merged={merged}")
    check("store stays under entry cap", len(store._store) <= MAX_ENTRIES, f"size={len(store._store)}")

    store.merge_gossip([
        {"key": f"/overflow/{i}", "value": {"i": i}, "ts": 2.0} for i in range(MAX_ENTRIES * 2)
    ])
    check("store bounded after overflow", len(store._store) <= MAX_ENTRIES, f"size={len(store._store)}")

    check("non-dict value rejected", store.merge_gossip([{"key": "/bad", "value": "str", "ts": 1.0}]) == 0)
    check("oversized key rejected", store.merge_gossip([{"key": "x" * 5000, "value": {}, "ts": 1.0}]) == 0)
    check("non-finite ts rejected", store.merge_gossip([{"key": "/nan", "value": {}, "ts": float("nan")}]) == 0)
    check("non-numeric ts rejected", store.merge_gossip([{"key": "/ts", "value": {}, "ts": "soon"}]) == 0)
    huge = {"k": "v" * (64 * 1024)}
    check("oversized value rejected", store.merge_gossip([{"key": "/huge", "value": huge, "ts": 1.0}]) == 0)
    check("oversized put rejected", (store.put("/huge2", huge), "/huge2" not in store._store)[1])
    check(
        "a future-dated record is rejected, not stored forever",
        store.merge_gossip(
            [{
                "key": "/future", "value": {"ok": True},
                "ts": time.time() + MAX_CLOCK_SKEW + 60,
            }]
        ) == 0
        and store.get("/future") is None,
    )


# ── bencode parser ───────────────────────────────────────────────────────────
def test_bencode_bounds() -> None:
    print("\n-- bencode parser --")
    check("valid int", bdecode(b"i5e") == 5)
    check("valid dict", bdecode(b"d1:ai1ee") == {b"a": 1})
    check("valid list", bdecode(b"l1:ai2ee") == [b"a", 2])

    for label, blob in {
        "truncated int": b"i5",
        "truncated string": b"5:ab",
        "string overruns buffer": b"99:ab",
        "invalid marker": b"z",
        "deep nesting": b"l" * 500 + b"e" * 500,
    }.items():
        try:
            bdecode(blob)
        except ValueError:
            check(f"rejects {label}", True)
        except RecursionError:
            check(f"rejects {label}", False, "raised RecursionError")
        else:
            check(f"rejects {label}", False, "no exception")


# ── attachment ids ───────────────────────────────────────────────────────────
def test_attachment_ids() -> None:
    print("\n-- attachment ids --")
    safe = attachment_id({"file_id": "3f2a9c1e-4b7d-4a1e-9c3f-0123456789ab"})
    check("clean id preserved", safe == "3f2a9c1e-4b7d-4a1e-9c3f-0123456789ab", safe)
    hostile = attachment_id({"file_id": '"><img src=x onerror=alert(1)>'})
    check("hostile id hashed", not any(ch in hostile for ch in '<>"\' '), hostile)
    check("hostile id still stable", hostile == attachment_id({"file_id": '"><img src=x onerror=alert(1)>'}))
    check("missing id falls back to digest", len(attachment_id({"name": "a", "size": 1})) == 24)


# ── downloads folder resolver ────────────────────────────────────────────────
def test_downloads_resolver() -> None:
    print("\n-- downloads resolver --")
    check("empty falls back to default", resolve_downloads_dir("") == DATA_ROOT / "files")
    check("none falls back to default", resolve_downloads_dir(None) == DATA_ROOT / "files")
    check("dot falls back to default", resolve_downloads_dir(".") == DATA_ROOT / "files")
    check("absolute respected", resolve_downloads_dir("D:/MyDownloads") == Path("D:/MyDownloads"))
    check("relative resolved against root", resolve_downloads_dir("files") == DATA_ROOT / "files")
    check("subfolder resolved against root", resolve_downloads_dir("dl/files") == DATA_ROOT / "dl" / "files")


def main() -> int:
    test_safe_filename()
    test_path_containment()
    test_t2t_transfer_containment()
    test_t2t_requires_e2ee()
    test_server_host_authority()
    test_dht_caps()
    test_bencode_bounds()
    test_attachment_ids()
    test_downloads_resolver()

    print()
    failed = [label for label, passed in checks if not passed]
    print(f"{len(checks) - len(failed)}/{len(checks)} checks passed")
    if failed:
        print("FAILED:")
        for label in failed:
            print(f"  - {label}")
    print("RESULT:", "PASS" if not failed else "FAIL")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
