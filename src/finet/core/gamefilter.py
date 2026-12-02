"""Moderation of user-entered game names (custom favourite games).

Two layers decide whether a custom name is accepted:

1. the regular multi-language banword filter (``finet.moderation.banwords``);
2. an extra game-name blacklist that ships **encrypted and authenticated**
   (AES-256-GCM).  It is not stored as a readable ``.txt`` file, so it cannot be
   edited with a text editor: any change to the blob makes decryption fail.

Fail-closed: if the blacklist cannot be decrypted (corrupted or tampered), custom
games are refused altogether instead of being let through unchecked.  Names that
exist in the built-in catalogue never need the blacklist.

Note: the key lives inside the program, so this is tamper-*evident* protection
against casual editing, not a defence against someone who rebuilds the program.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import unicodedata
import zlib
from functools import lru_cache
from typing import Optional, Tuple

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from finet.moderation.banwords import get_filter, normalize

logger = logging.getLogger("finet.core.gamefilter")

NAME_MIN = 2
NAME_MAX = 48

_AAD = b"finet.game-blacklist.v1"
_KEY_SEED = b"finet|game-blacklist|v1|" + bytes([0x5A, 0xC3, 0x19, 0xE7, 0x42, 0x8D, 0xB0, 0x6F])

_BLOB = """
Lzzsn2hF7VbtsNckg/sB5F15leq+aAb1IW1Jj+iv9mEV6Cfjq3QSt7xg1ZwiHtVPphGfSKGX85BFAMFISLrQgBLBMF9cPKPB
r13De1PWOU/yxpe12THeMCeXAFH+7P2vJ2N5AyhxoROKRgHuoyYFPjxVBQuKHHPU7nuXYYAod7XcO4ntNDc8xsE3QayJ74Jz
baAEt56S1p/r7nNqGfkovLGM7J+XqrgKh2qUjIAImd9a10lFV8oYivJ6TfgmZjQJAAZ9gK0e47EnKcX9+6AqmeENV2LV1zP8
bAxRbIpbcRN2LP+Kjy7Qt6O7U4tFVxPl56s+8C/gvfYA+4nQEzgZ2SaIqOAHd96IJaOfCW1ZVLtE6mAdeXKbPR6R8qCJ+V0x
J/FNv/DWuPRnE2p92o9ARzAbiH/9xsbguI6wGqqT7mUX1YegdKtcp0a0ara5xNQXyIarau+4UI9cY7CaVCqs8OCHdObppipV
6pXbT6elYnNc2zTYkPYWmVzA4G4UsRQQ/uRNNTNLqRI7qSlHQFsgVQEG+x9j2+aMn3cyWivaqAyVUch2cWONIQtSFSg/0SZ/
uwSjK13lutfDSHHC4BEVzxH31FCuxGA4ubYCWre3MT8TdZ+GI9+78saBtKE7hEyBR+t278f53L95G4U2lYQB/hGYW+YynmUV
9R17MMoOrzuGQTQ78ulAz9Vyx4FdaN45P3qXv7ixrcgl/jR363KdZCXE4im0Xx1P760S9y7u7cA7GsGq1DFARFKOsbWUGUy4
6U9i8spVhjSFoPh5ZQt28Wngid1imFdR3ruI5czHw7faPkXIuSALazd3vTQOSrJmXNYfEk9VRQc/XLwQOtNHkNHhi2goL4fO
2PrJ5BCW5pk1ENpVvDE/Hk1Z/sR8b2dGVIR0k2EnbHxsQO7hw9xiJUrKXniyzoC9DvG8UCFECU7H2+R7/d41SI8/10bHCexy
wbhuNZUp5elNIHVqzadJ03u0iw0qby8CfqxWtVp8Q1iQKsLLAN7uXD3hg9/V+FlkSmLztaxDaLwpYDZaGe9RHlxqoQhB4Qy3
A/B2VDRPnAVMN8qD9J/bSBcKirKaEVsbuMm3fhaukbeDq7QcIYZ8bYK3iSE3Hhtvf5lKc71jJ6hP9EhVMVl383Fk8AAD5V2T
ywzyYD1ZLuy4zeF+KYgm/9vm9qnpUNCZfF68iEAOdc7ysV8wRm6gIb+ikIiwi8pxshDnItwCH7O5RkwcHp5+r9unBOD+Lj+C
wDkPHawKBU6an8niagfd+MVR9BZCfNulaiJvMyC3WiGw+aCYBCplMM7ernO8L3lbcriTF7nayn+j7If1CPg+o9RzyQZ2zrKj
QYGkaIrNKeEBr43x8eh7UgPvatBBPzOPUEONNm7z9JDT7qVIxrNJuyXvfuPq3+a2Z9YfHAv5X3GrFfGK/yYXR2h3wXk82cBM
39HZvLVnyZZg48rqXdxyiosazYeGGjw1ynmtnLdyiXloKxaDVBGY+uDu1O+XgUmeGPxEQXJQ24Bz9hHHlzFrk7OlT4mBOcWM
JBOxtwxNx9ABMfa8Om64ZejO1nlPH/AhwMfhhk/BLElFiY9G7zZsS3nx2gnBSxrtD21u7pU4+Bb+gTa8Y4QUBILZnxUR2g==
"""

#: Latin letters that look like Cyrillic ones and back, so "пиздa" or "fuсk"
#: written with a mixed alphabet is still caught.
_TO_CYR = str.maketrans("abcehkmoptxy", "авсенкмортху")
_TO_LAT = str.maketrans("авсенкмортху", "abcehkmoptxy")

#: Latin roots that are matched even inside a longer word ("motherfucker").
#: Kept short and unambiguous so ordinary titles are not rejected by accident.
_SUBSTRING_ROOTS = (
    "fuck", "shit", "bitch", "nigger", "nigga", "faggot", "whore",
    "hitler", "porn", "hentai", "pedophil", "paedophil", "blowjob",
)

_URL_RE = re.compile(
    r"(https?://|www\.|@\w{3,}"
    r"|\b[a-z0-9-]{2,}\.(?:com|net|org|ru|io|gg|me|xyz|tk|su|ua|by|kz|to|ly|cc|tv|app|dev|info|biz|top|site|online|shop|store)\b)",
    re.IGNORECASE,
)

_ALLOWED_PUNCT = set(" -_:.,'’!&+()#™®·/")


@lru_cache(maxsize=1)
def _blacklist() -> Optional[Tuple[str, ...]]:
    """Decrypt the blacklist once; ``None`` means it is damaged (fail closed)."""
    try:
        raw = base64.b64decode("".join(_BLOB.split()))
        key = hashlib.sha256(_KEY_SEED).digest()
        plain = AESGCM(key).decrypt(raw[:12], raw[12:], _AAD)
        words = json.loads(zlib.decompress(plain).decode("utf-8"))["words"]
        cleaned = {normalize(str(w)) for w in words}
        cleaned.discard("")
        return tuple(sorted(cleaned, key=len, reverse=True))
    except Exception:  # noqa: BLE001 - any failure means "do not trust"
        logger.error("game blacklist could not be decrypted; custom games are disabled")
        return None


def blacklist_size() -> int:
    words = _blacklist()
    return len(words) if words else 0


def _variants(text: str) -> set[str]:
    base = normalize(text).replace("ё", "е")
    variants = {base}
    # "f u c k" / "п и з д" -> glue runs of single letters back together.
    out: list[str] = []
    run: list[str] = []
    for token in base.split():
        if len(token) == 1:
            run.append(token)
            continue
        if run:
            out.append("".join(run))
            run = []
        out.append(token)
    if run:
        out.append("".join(run))
    variants.add(" ".join(out))
    for item in list(variants):
        variants.add(item.translate(_TO_CYR))
        variants.add(item.translate(_TO_LAT))
    return variants


def _word_hits(word: str, text: str) -> bool:
    escaped = re.escape(word)
    if any(ord(ch) > 127 for ch in word):
        # Cyrillic roots: match a word *start*, so "пизд" catches "пиздец".
        pattern = r"(?<!\w)" + escaped
    elif len(word) <= 3 or " " in word:
        pattern = r"(?<!\w)" + escaped + r"(?!\w)"
    else:
        pattern = r"(?<!\w)" + escaped + r"(?:s|es|ed|er|ers|ing)?(?!\w)"
    return re.search(pattern, text) is not None


def _blacklisted(name: str) -> bool:
    words = _blacklist()
    if words is None:
        return True
    for text in _variants(name):
        squashed = text.replace(" ", "")
        if any(root in squashed for root in _SUBSTRING_ROOTS):
            return True
        if any(_word_hits(word, text) for word in words):
            return True
    return False


def _clean_name(raw: object) -> str:
    text = unicodedata.normalize("NFKC", str(raw or ""))
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C" or ch == " ")
    return " ".join(text.split())


def validate_game_name(raw: object) -> Tuple[str, str, bool]:
    """Return ``(name, error_code, is_custom)``; an empty error code means OK.

    Error codes map to the ``game_err_<code>`` strings in the UI.  Names found in
    the catalogue are accepted as they are; everything else is a *custom* game
    and goes through the length, character, URL, banword and blacklist checks.
    """
    from finet.core.games import find_catalog

    name = _clean_name(raw)
    if not name:
        return "", "empty", True
    known = find_catalog(name)
    if known:
        return known, "", False
    if len(name) < NAME_MIN:
        return name, "too_short", True
    if len(name) > NAME_MAX:
        return name, "too_long", True
    if not all(ch.isalnum() or ch in _ALLOWED_PUNCT for ch in name):
        return name, "chars", True
    if sum(ch.isalnum() for ch in name) < 2:
        return name, "chars", True
    if _URL_RE.search(name):
        return name, "url", True
    if _blacklist() is None:
        return name, "unavailable", True
    try:
        if get_filter().find(name) is not None:
            return name, "banned", True
    except Exception:  # noqa: BLE001 - a broken filter must not let names through
        return name, "unavailable", True
    if _blacklisted(name):
        return name, "banned", True
    return name, "", True
