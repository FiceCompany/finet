"""Quick smoke tests for identity, account, banwords (no GUI)."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from finet.core.config import USERS_DIR, ensure_runtime_dirs, NID_HEX_LEN
from finet.core.identity import generate_identity_seed, generate_nid, generate_linklocal
from finet.core.account import register_account, login_account, account_path
from finet.core.crypto import hash_password
from finet.moderation.banwords import BanwordFilter, normalize
from finet.network.protocols.server import make_join_code, parse_join_code
from finet.network.dht import DHTStore


def test_nid():
    pw_hash, _ = hash_password("secret")
    seed, salt = generate_identity_seed("Alice", "#00ff41", "Verdana", "Consolas", pw_hash)
    nid = generate_nid(seed)
    assert len(nid) == NID_HEX_LEN, len(nid)
    assert all(c in "0123456789ABCDEF" for c in nid)
    ll = generate_linklocal(seed)
    assert len(ll) == 16
    print("OK identity", nid[:12], ll)


def test_account():
    ensure_runtime_dirs()
    name = "_test_user_finet"
    path = account_path(name)
    if path.exists():
        path.unlink()
    acc = register_account(name, "pass123", "#112233", "Arial", "Consolas")
    assert len(acc.nid) == NID_HEX_LEN
    loaded = login_account(path, "pass123")
    assert loaded.nid == acc.nid
    assert loaded.linklocal == acc.linklocal
    path.unlink()
    print("OK account")


def test_banwords():
    f = BanwordFilter()
    assert f.find("this is fuck bad") is not None
    assert f.is_clean("hello world")
    print("OK banwords", len(f.words))


def test_fms():
    code = make_join_code("abc", "peer1", "key")
    a, b, c, *_ = parse_join_code(code)
    assert (a, b, c) == ("abc", "peer1", "key")
    print("OK fms", code[:20])


def test_dht():
    d = DHTStore()
    d.put_nid("ABC", {"peer_id": "x"})
    assert d.get_nid("ABC")["peer_id"] == "x"
    print("OK dht")


if __name__ == "__main__":
    test_nid()
    test_account()
    test_banwords()
    test_fms()
    test_dht()
    print("ALL PASSED")
