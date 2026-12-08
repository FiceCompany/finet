"""Multi-language banword filter."""
from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from pathlib import Path
from typing import Dict, Iterable, Optional, Set

from finet.core.config import BANWORDS_DIR, RESOURCES_DIR
from finet.moderation.wordlists import DEFAULTS

logger = logging.getLogger("finet.banwords")

LANGS = list(DEFAULTS.keys())

#: One sealed list instead of seventeen editable text files.  BayEvery is the
#: one surface where a word list decides what strangers read, so the shipped
#: list must not be something a user can quietly rewrite: the runtime reads this
#: blob — AES-256-GCM, so a single flipped byte fails the tag — and never the
#: plain ``.txt`` files.  ``tools/build_banwords.py`` regenerates it.
SEALED_NAME = "finet-banwords.bin"
SEAL_MAGIC = b"FBWM1"
SEAL_INFO = b"finet.banwords.v1"
SEAL_SALT_LEN = 16
SEAL_NONCE_LEN = 12
SEAL_TAG_LEN = 16

#: Seed the blob key is derived from.  It ships inside the executable, so this
#: is obfuscation, not secrecy: it stops a word being removed in a text editor
#: and makes a forged list fail authentication, but somebody who reads the code
#: can extract the seed and rebuild a blob.  Integrity of the shipped files as a
#: whole is what ``core.integrity``'s signed manifest covers.
SEAL_SEED = b"finet.banwords.sealed.v1|7c1f4a9e2d6b5a30"

LEET_MAP = str.maketrans({
    "0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s",
})
_SEP_RE = re.compile(r"[\s\-_\.\,\!\?\*]+")
_SINGLE_LETTER_RE = re.compile(r"(?<!\w)\w(?!\w)")


#: Characters that read as the same letter in Cyrillic and Latin.  "cука" with a
#: Latin ``c`` is the same word to a reader and to a moderation team, so the
#: comparison treats each pair as one character instead of letting the alphabet
#: hide it.
_HOMOGLYPHS = {
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x",
    "к": "k", "м": "m", "т": "t", "в": "b", "н": "h", "і": "i", "ѕ": "s",
    "ј": "j", "ԁ": "d", "ԛ": "q", "ԝ": "w",
}
_HOMOGLYPH_SETS = {}
for _cyr, _lat in _HOMOGLYPHS.items():
    _pair = frozenset((_cyr, _lat))
    _HOMOGLYPH_SETS[_cyr] = _pair
    _HOMOGLYPH_SETS[_lat] = _pair


def _word_pattern(word: str) -> str:
    """A regex for ``word`` where look-alike letters are interchangeable."""
    parts = []
    for ch in word:
        pair = _HOMOGLYPH_SETS.get(ch)
        if pair:
            parts.append("[" + "".join(re.escape(c) for c in sorted(pair)) + "]")
        else:
            parts.append(re.escape(ch))
    return "".join(parts)


def _normalize(text: str, leet: bool = True) -> str:
    # casefold, unlike lower(), handles Unicode case pairs (for example ß).
    text = unicodedata.normalize("NFKC", text).casefold()
    if leet:
        text = text.translate(LEET_MAP)
    text = "".join(
        c for c in text
        if unicodedata.category(c) not in ("Cf", "Mn")
    )
    text = _SEP_RE.sub(" ", text)
    return text.strip()


def normalize(text: str) -> str:
    return _normalize(text, True)


# ── the sealed list ─────────────────────────────────────────────────────────
def derive_seal_key(salt: bytes) -> bytes:
    """The AES key for one blob.  Shared by the builder and the reader."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=salt, info=SEAL_INFO
    ).derive(SEAL_SEED)


def seal_words(mapping: Dict[str, Iterable[str]]) -> bytes:
    """Encrypt ``{language: words}`` into the one file the client ships."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    langs: Dict[str, list] = {}
    for code, words in mapping.items():
        cleaned = sorted({normalize(str(word)) for word in words if str(word).strip()})
        if cleaned:
            langs[str(code)] = cleaned
    doc = {"schema": 1, "langs": langs}
    plain = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    salt = os.urandom(SEAL_SALT_LEN)
    nonce = os.urandom(SEAL_NONCE_LEN)
    body = AESGCM(derive_seal_key(salt)).encrypt(nonce, plain, SEAL_MAGIC + salt)
    return SEAL_MAGIC + salt + nonce + body


def open_sealed_words(raw: bytes) -> Optional[Set[str]]:
    """Every word in a blob, or ``None`` when it is damaged or was replaced."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        head = len(SEAL_MAGIC) + SEAL_SALT_LEN + SEAL_NONCE_LEN + SEAL_TAG_LEN
        if not raw.startswith(SEAL_MAGIC) or len(raw) < head:
            return None
        offset = len(SEAL_MAGIC)
        salt = raw[offset:offset + SEAL_SALT_LEN]
        offset += SEAL_SALT_LEN
        nonce = raw[offset:offset + SEAL_NONCE_LEN]
        offset += SEAL_NONCE_LEN
        plain = AESGCM(derive_seal_key(salt)).decrypt(
            nonce, raw[offset:], SEAL_MAGIC + salt
        )
        doc = json.loads(plain.decode("utf-8"))
    except Exception:
        return None
    langs = doc.get("langs") if isinstance(doc, dict) else None
    if not isinstance(langs, dict):
        return None
    words: Set[str] = set()
    for entries in langs.values():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            word = normalize(str(entry))
            if word:
                words.add(word)
    return words


class BanwordFilter:
    def __init__(self, banwords_dir: Path | None = None):
        self.dir = banwords_dir or BANWORDS_DIR
        #: An explicit directory means the caller (a test, a custom list) wants
        #: exactly those files.  The shipped build never passes one, so it reads
        #: only the sealed blob.
        self.explicit_dir = banwords_dir is not None
        #: True when the loaded words came from the authenticated blob.
        self.sealed = False
        self.words: Set[str] = set()
        self._entries: list[tuple[str, bool, Optional[re.Pattern[str]], str]] = []
        self._indexed_words: Optional[frozenset[str]] = None
        self.load()

    def _sealed_paths(self) -> list[Path]:
        return [
            RESOURCES_DIR / "banwords" / SEALED_NAME,
            self.dir / SEALED_NAME,
        ]

    def _load_sealed(self) -> tuple[Set[str], bool]:
        """``(words, present)`` from the sealed blob.

        Deleted, truncated or edited blob all end in ``present=True`` with no
        words: the caller then uses the built-in list.  Falling back to the
        ``.txt`` directory instead would make "delete the blob, edit a text
        file" the way around the whole thing.
        """
        for path in self._sealed_paths():
            try:
                if not path.is_file():
                    continue
                raw = path.read_bytes()
            except OSError:
                continue
            words = open_sealed_words(raw)
            if words is None:
                logger.error(
                    "Banword list %s is damaged or was replaced; using the built-in list",
                    path,
                )
                return set(), True
            self.sealed = True
            return words, True
        return set(), False

    def _load_dir(self) -> None:
        # Resource files are the source of truth for an explicit directory.
        # Defaults are deliberately used only for a missing language file:
        # rewriting resources here used to silently restore words that a user
        # had removed.
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            # A read-only wordlist directory is still usable: the built-in
            # DEFAULTS below cover every language.
            pass
        for lang in LANGS:
            path = self.dir / f"{lang}.txt"
            entries = DEFAULTS[lang] if not path.exists() else ()
            try:
                if path.exists():
                    entries = path.read_text(encoding="utf-8", errors="ignore").splitlines()
                for line in entries:
                    w = normalize(line.split("#")[0].strip())
                    if w:
                        self.words.add(w)
            except Exception:
                continue

    def _add_defaults(self) -> None:
        for entries in DEFAULTS.values():
            for line in entries:
                w = normalize(str(line).split("#")[0].strip())
                if w:
                    self.words.add(w)

    def _rebuild_index(self) -> None:
        entries: list[tuple[str, bool, Optional[re.Pattern[str]], str]] = []
        for w in sorted(self.words, key=len, reverse=True):
            is_cjk = any("\u3040" <= ch <= "\u30ff" or "\u3400" <= ch <= "\u9fff" for ch in w)
            compiled = (
                None
                if is_cjk
                else re.compile(r"(?<![^\W\d_])" + _word_pattern(w) + r"(?![^\W\d_])")
            )
            entries.append((w, is_cjk, compiled, w.replace(" ", "")))
        self._entries = entries
        self._indexed_words = frozenset(self.words)

    def load(self) -> None:
        self.words.clear()
        try:
            if self.explicit_dir:
                self._load_dir()
                return
            words, present = self._load_sealed()
            if present:
                self.words.update(words)
                if not self.words:
                    self._add_defaults()
                return
            # No sealed list in a source checkout: the compiled-in list is still
            # trusted, the editable one is not.
            self._add_defaults()
        finally:
            self._rebuild_index()

    def add_words(self, words: Iterable[str]) -> None:
        for w in words:
            n = normalize(w)
            if n:
                self.words.add(n)
        self._rebuild_index()

    def find(self, text: str) -> Optional[str]:
        norm = normalize(text)
        if not norm:
            return None
        if (
            self._indexed_words is None
            or len(self._indexed_words) != len(self.words)
            or self._indexed_words != self.words
        ):
            self._rebuild_index()
        # The same text without the leet table.  The table turns a trailing
        # "123" into "i23", which makes `fuck123` look like `fucki23` and hides
        # the word behind what is now a letter; matching the unsubstituted form
        # too keeps the suffix from acting as a disguise.
        plain = _normalize(text, False)
        forms = [norm] if plain == norm else [norm, plain]
        # Letters spaced out one by one escape a word boundary — "п о х у й" is
        # the standard way around a wordlist — so a text that is mostly
        # one-letter tokens is also searched with its spaces dropped.  The gate
        # matters: squeezing every text would make `hell` match inside `hello
        # how are you`, which is a false positive on ordinary English.
        single_letters = len(_SINGLE_LETTER_RE.findall(norm))
        squeezed = norm.replace(" ", "") if single_letters >= 3 else ""
        # Prefer longer matches first (pre-sorted in self._entries)
        for w, is_cjk, compiled, compact in self._entries:
            # CJK text normally has no whitespace word delimiters.  For those
            # entries an exact Unicode substring is the meaningful boundary.
            if is_cjk:
                if any(w in form for form in forms) or (
                    squeezed and len(w) >= 4 and w in squeezed
                ):
                    return w
                continue
            # Normalized punctuation and repeated whitespace are spaces.  The
            # boundary is "not a letter" rather than "not a word character":
            # `hell` must not match inside `hello`, but `fuck123` is the same
            # word with a suffix and has to be caught.
            if compiled is not None and any(compiled.search(form) for form in forms):
                return w
            if squeezed and len(w) >= 4 and compact in squeezed:
                return w
        return None

    def is_clean(self, text: str) -> bool:
        return self.find(text) is None

    def count(self) -> int:
        return len(self.words)


_default: Optional[BanwordFilter] = None


def get_filter() -> BanwordFilter:
    global _default
    if _default is None:
        _default = BanwordFilter()
    return _default
