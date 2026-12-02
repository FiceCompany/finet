#!/usr/bin/env python3
"""Build the sealed BayEvery banword list.

The client does not read the ``.txt`` files at runtime any more: it reads one
authenticated blob, so a word cannot be removed by editing a text file and a
forged list fails its AEAD tag.  This script is the only thing that produces
that blob, and it also carries the extra entries that were added by hand — the
``EXTRA`` table below keeps them across a rebuild instead of being lost the next
time somebody regenerates the file from the ``.txt`` sources.

Usage:
    python tools/build_banwords.py             # rewrite the shipped blob
    python tools/build_banwords.py --check     # report counts, write nothing
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from finet.moderation.banwords import (  # noqa: E402
    SEALED_NAME,
    normalize,
    seal_words,
)

#: Where the plain sources live.  They stay in the tree on purpose: they are the
#: readable origin of the list and the seed data for a fresh install, but the
#: client no longer loads them.
SOURCE_DIR = PROJECT_ROOT / "resources" / "banwords"
TARGET = SOURCE_DIR / SEALED_NAME

#: Entries added on top of the text sources.  Kept here so a rebuild keeps them.
#: Deliberately short forms: the filter matches whole words, and a root like
#: "хуй" also catches "хуйня", "хуёвый" only if that form is listed too — hence
#: the explicit inflections instead of hopeful wildcards.
EXTRA: dict[str, tuple[str, ...]] = {
    "ru": (
        "хуй", "хуйня", "хуёвый", "хуево", "хуила", "нахуй", "нихуя", "похуй", "хуйло",
        "пизда", "пиздец", "пиздатый", "распиздяй", "пиздёж",
        "блядь", "блядина", "блядство", "бля", "бляха",
        "ебать", "ебал", "ебало", "ебанутый", "ебануться", "ебаный", "ебля", "заебал",
        "заебало", "наебал", "отъебись", "уебище", "уёбок",
        "мудак", "мудила", "мудозвон", "мудацкий",
        "гандон", "гондон", "долбоёб", "долбоеб", "пидор", "пидорас", "пидрила",
        "сука", "сучка", "сукин", "сучонок",
        "манда", "мандавошка", "шлюха", "шалава", "проститутка",
        "говно", "гавно", "говнюк", "говнище", "дерьмо", "срать", "насрать", "сраный",
        "жопа", "жопой", "жопу", "задница", "жопошник",
        "уёбище", "урод", "дебил", "дебилоид", "идиот", "кретин", "придурок", "чмо",
        "тварь", "мразь", "мразота", "падла", "падлюка", "гнида",
    ),
    "en": (
        "fuck", "fucking", "fucked", "fucker", "fuckers", "motherfucker", "clusterfuck",
        "shit", "shitty", "shitting", "bullshit", "horseshit", "shithead", "shitstain",
        "bitch", "bitches", "bitchy", "sonofabitch",
        "cunt", "cunts", "twat", "twats",
        "asshole", "assholes", "arsehole", "dickhead", "dickheads", "dick", "dicks",
        "prick", "pricks", "wanker", "wankers", "tosser", "bastard", "bastards",
        "slut", "sluts", "whore", "whores", "skank", "hoe",
        "retard", "retarded", "moron", "idiot", "imbecile", "scumbag", "douchebag",
        "nigger", "niggers", "faggot", "faggots", "tranny", "kike", "spic", "chink",
        "rape", "rapist", "pedo", "pedophile", "nonce",
        "kill yourself", "kys", "hang yourself",
        # Masked spellings.  ``normalize`` turns the mask into a space, so
        # "f*ck" arrives as "f ck" and is only found if that exact form is
        # listed: a wildcard-tolerant matcher would also hit "fack"/"feck".
        "f ck", "fck", "fcuk", "f uck", "sh t", "sht", "b tch", "btch",
        "c nt", "d ck", "dick", "wh re", "whre", "a shole", "ashole",
    ),
    "uk": (
        "хуй", "хуйня", "пізда", "піздець", "блядь", "бля", "їбати", "їбав", "єбать",
        "мудак", "гандон", "підор", "сука", "шльондра", "говно", "лайно", "жопа", "дурень",
    ),
    "be": ("хуй", "пізда", "блядзь", "ебаць", "мудак", "сука", "говно"),
    "kk": ("хуй", "пизда", "блядь", "ебать", "мудак", "сука"),
    "de": (
        "scheiße", "scheisse", "scheiss", "arschloch", "arschlöcher", "wichser",
        "fotze", "fotzen", "hurensohn", "hure", "schlampe", "missgeburt", "spast",
        "fick", "gefickt", "verdammt", "kacke", "dummkopf",
    ),
    "fr": (
        "merde", "putain", "con", "connard", "connasse", "salope", "salopard",
        "enculé", "encule", "enculer", "fdp", "fils de pute", "bordel", "bite", "couille",
        "nique", "niquer", "ta gueule", "chier",
    ),
    "es": (
        "puta", "puto", "putamadre", "hijo de puta", "mierda", "coño", "cono",
        "cabrón", "cabron", "gilipollas", "imbécil", "imbecil", "pendejo", "polla",
        "joder", "jodete", "maricón", "maricon", "zorra", "culero",
    ),
    "it": (
        "cazzo", "stronzo", "stronza", "merda", "puttana", "troia", "vaffanculo",
        "fanculo", "coglione", "coglioni", "minchia", "porca", "bastardo",
    ),
    "pt": (
        "merda", "porra", "caralho", "puta", "puto", "filho da puta", "foder",
        "fodase", "corno", "viado", "bicha", "idiota", "otário", "otario",
    ),
    "tr": (
        "orospu", "orospu cocugu", "siktir", "sikeyim", "amk", "aq", "yavsak",
        "pezevenk", "pic", "got", "salak", "aptal", "gerizekali",
    ),
    "pl": (
        "kurwa", "chuj", "chuja", "pizda", "pierdol", "pierdolony", "jebac",
        "jebany", "skurwysyn", "suka", "gówno", "gowno", "debil", "idiota",
    ),
    "zh": ("操", "操你妈", "妈的", "傻逼", "傻屄", "滚蛋", "贱人", "妓女"),
    "ja": ("くそ", "ちくしょう", "死ね", "きもい", "ばか", "あほ"),
    "ko": ("씨발", "시발", "좆", "병신", "지랄", "개새끼"),
    "hy": ("բոզ", "շուն", "ապուշ", "հիմար", "անասուն"),
    "uz": ("sikish", "am", "jalab", "harom", "tupoy"),
}


def read_sources() -> dict[str, list[str]]:
    """Every ``<lang>.txt`` in the resource folder, as ``{lang: lines}``."""
    words: dict[str, list[str]] = {}
    for path in sorted(SOURCE_DIR.glob("*.txt")):
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        entries = [line.split("#")[0].strip() for line in text.splitlines()]
        words[path.stem] = [entry for entry in entries if entry]
    return words


def merged() -> dict[str, list[str]]:
    words = read_sources()
    for lang, extra in EXTRA.items():
        bucket = words.setdefault(lang, [])
        bucket.extend(extra)
    # Normalise here as well: the counts printed below are what the client sees.
    for lang, entries in list(words.items()):
        words[lang] = sorted({normalize(entry) for entry in entries if normalize(entry)})
    return {lang: entries for lang, entries in words.items() if entries}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="report, do not write")
    args = parser.parse_args()

    words = merged()
    total = sum(len(entries) for entries in words.values())
    for lang in sorted(words):
        print(f"  {lang:3} {len(words[lang]):4}")
    print(f"total: {total} words in {len(words)} languages")
    if args.check:
        print(f"would write: {TARGET}")
        return 0

    blob = seal_words(words)
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_bytes(blob)
    print(f"wrote {TARGET} ({len(blob)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
