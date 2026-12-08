"""Every caption the interface can ask for must exist in both languages.

A missing key is not a silent fallback here: ``T`` hands back the key itself,
which shows up on screen as ``attach_limit``.  So the dictionary is checked
against the call sites instead of against somebody's memory.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.ui.i18n import LANG_DICT  # noqa: E402

SRC = ROOT / "src" / "finet"
CHECKS = 0
FAILURES = 0


def ok(label: str, condition: bool, detail: str = "") -> None:
    global CHECKS, FAILURES
    CHECKS += 1
    if condition:
        print(f"  [ok] {label}")
    else:
        FAILURES += 1
        print(f"  [FAIL] {label}{(' — ' + detail) if detail else ''}")


def py_files():
    for path in sorted(SRC.rglob("*.py")):
        if path.name == "i18n.py":
            continue
        yield path, path.read_text(encoding="utf-8", errors="replace")


# ── 1. the two dictionaries hold the same keys ───────────────────────────────
ru, en = LANG_DICT["RU"], LANG_DICT["EN"]
ok("both languages are present", set(LANG_DICT) >= {"RU", "EN"}, str(sorted(LANG_DICT)))
missing_en = sorted(set(ru) - set(en))
missing_ru = sorted(set(en) - set(ru))
ok("EN has every RU key", not missing_en, ", ".join(missing_en[:8]))
ok("RU has every EN key", not missing_ru, ", ".join(missing_ru[:8]))
ok("no key is empty", not [k for k, v in ru.items() if not str(v).strip()],
   ", ".join(k for k, v in ru.items() if not str(v).strip())[:120])

# ── 2. placeholders match between the languages ─────────────────────────────
FIELDS = re.compile(r"\{([0-9a-zA-Z_]+)")


def fields(text: str) -> set:
    return set(FIELDS.findall(str(text)))


bad_fields = []
for key, value in ru.items():
    other = en.get(key)
    if other is None:
        continue
    if fields(value) != fields(other):
        bad_fields.append(f"{key}: {sorted(fields(value))} vs {sorted(fields(other))}")
ok("every key takes the same arguments in both languages", not bad_fields,
   "; ".join(bad_fields[:5]))

# ── 3. every literal T("…") call resolves ───────────────────────────────────
STATIC = re.compile(r"""\bT\(\s*(["'])([0-9a-z_]+)\1""")
rows = []
for path, text in py_files():
    for line_no, line in enumerate(text.splitlines(), 1):
        for m in STATIC.finditer(line):
            rows.append((path.relative_to(SRC).as_posix(), line_no, m.group(2)))
ok("the interface asks for translated text", len(rows) > 400, f"found {len(rows)}")
unknown = [(f, n, k) for f, n, k in rows if k not in ru or k not in en]
ok("every static key exists in RU and EN", not unknown,
   "; ".join(f"{f}:{n}:{k}" for f, n, k in unknown[:6]))

# ── 4. the dynamic key families really have members ─────────────────────────
# ``T(f"call_{state}")`` cannot be checked literally, so the families the code
# builds by hand are pinned here as data.
from finet.ui.boards import TOOLS as BOARD_TOOLS  # noqa: E402

DYNAMIC = {
    # _set_call_ui is only ever handed these literals.
    "call_": ("idle", "active", "ringing", "connecting", "outgoing"),
    "state_": ("connected", "connecting", "searching", "idle", "stopped", "error",
               "no_routers", "mapped", "pending", "unavailable", "invalid",
               "disabled", "off", "failed", "unconfigured"),
    "tool_": tuple(BOARD_TOOLS),
    "gender_": ("none", "she", "he", "nb"),
    "conn_mode_": ("dht", "bootstrap", "connections", "server"),
    # _on_progress in the Drop tab builds drop_state_<state> for these.
    "drop_state_": ("preparing", "ready", "connecting"),
    "net_choose_": ("dht", "dht_desc", "bootstrap", "bootstrap_desc",
                    "connections", "connections_desc", "server", "server_desc"),
    # The t2t transcript builds "your_<kind>" / "peer_<kind>" for the kinds it
    # renders as attachments — anything else falls through to a plain line.
    "your_": ("photo", "video", "file"),
    "peer_": ("photo", "video", "file"),
}
for prefix, suffixes in DYNAMIC.items():
    absent = [f"{prefix}{s}" for s in suffixes if f"{prefix}{s}" not in ru or f"{prefix}{s}" not in en]
    ok(f"dynamic family {prefix}* is complete", not absent, ", ".join(absent[:6]))

# ── 5. service tokens the UI promises to translate ──────────────────────────
# Services must not import ``finet.ui``, so they raise/emit the i18n key and the
# display site resolves it.  A renamed key would otherwise print itself.
SERVICE_TOKENS = [
    "attach_limit", "file_missing", "e2ee_no_recipient_key",
    "e2ee_fail_mismatch", "e2ee_fail_no_key", "e2ee_fail_decrypt",
    "e2ee_fail_sender", "e2ee_fail_replay", "e2ee_fail_expired",
    "char_limit", "banword", "slow_mode", "bay_attach_limit",
]
absent = [k for k in SERVICE_TOKENS if k not in ru or k not in en]
ok("service error tokens have translations", not absent, ", ".join(absent))

raised = re.compile(r"""(?:raise \w+|return False,|yield)\s*\(?["']([a-z][a-z0-9_]*)["']""")
emitted = set()
for path, text in py_files():
    if "services" not in path.parts:
        continue
    emitted.update(raised.findall(text))
# Only the snake_case tokens that look like prose keys are pinned; anything the
# UI maps by hand (slow:, banword) is covered above.
interesting = sorted(k for k in emitted if k in ru or k in en or "_" in k)
one_sided = [k for k in interesting if (k in ru) != (k in en)]
ok("service tokens are translated in both languages", not one_sided, ", ".join(one_sided[:6]))

# ── 6. T() keeps its documented failure mode loud ───────────────────────────
from finet.ui.i18n import T, set_lang  # noqa: E402

set_lang("EN")
ok("a missing key is returned verbatim", T("no_such_key_anywhere") == "no_such_key_anywhere")
ok("user prose passes through T()", T("hello friend") == "hello friend")
ok("a formatted key substitutes", T("public_servers_found", count=3) == en["public_servers_found"].format(count=3))
ok("a placeholder key keeps its marker when asked for bare",
   "{reason}" in T("join_denied"))
ok("a service can emit attach_limit without arguments",
   "{" not in T("attach_limit"), T("attach_limit"))
set_lang("RU")

print(f"{CHECKS - FAILURES}/{CHECKS} checks passed")
print("RESULT: FAIL" if FAILURES else "RESULT: PASS")
sys.exit(1 if FAILURES else 0)
