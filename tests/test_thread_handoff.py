"""The storage thread and the GUI speak in signals, never in posted timers.

``NetworkThread.run()`` starts an asyncio loop with ``run_until_complete`` and
never a Qt event loop.  A coroutine that runs there therefore cannot hand work
back to the interface with ``QTimer.singleShot``: the timer is born in a thread
with no loop to fire it in, the callback is dropped, and the user just sees a
feature that silently does nothing.  This is how the chat list and the room
transcripts stopped restoring after a restart.

Three invariants keep it that way, read straight off the source:

* no coroutine in the UI posts to a timer;
* every command the UI submits names an operation the thread handles — an
  unhandled one returns ``None`` quietly, the same silent failure;
* every signal the thread can emit is connected, and every signal the UI
  connects exists.
"""
from __future__ import annotations

import ast
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
sys.path.insert(0, SRC)

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

UI_DIR = os.path.join(SRC, "finet", "ui")
THREAD = os.path.join(SRC, "finet", "network", "thread.py")
SOURCE_GLOB = os.path.join(SRC, "finet")

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    print(f"  [{'ok' if passed else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))


def sources(root_dir: str) -> list[tuple[str, str]]:
    out = []
    for base, _dirs, files in os.walk(root_dir):
        if "__pycache__" in base:
            continue
        for name in sorted(files):
            if name.endswith(".py"):
                path = os.path.join(base, name)
                out.append((path, open(path, encoding="utf-8").read()))
    return out


def timers_in_coroutines() -> list[str]:
    """Every ``QTimer.singleShot`` written inside an ``async def`` in the UI."""
    found = []
    for path, text in sources(UI_DIR):
        tree = ast.parse(text, filename=path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and "singleShot" in ast.unparse(sub.func):
                    found.append(f"{os.path.relpath(path, ROOT)}:{node.name}:{sub.lineno}")
    return found


def submitted_ops() -> set[str]:
    """Every ``op`` the UI really hands to ``network.submit({...})``.

    Read with ``ast`` rather than a regex: a room packet payload also carries an
    ``"op"`` (``{"server_id": ..., "op": "rename", ...}``) and a text scan would
    report the room's channel edits as unhandled thread commands — a false
    failure that hid the real answer for a year.
    """
    import ast

    ops: set[str] = set()
    for _path, text in sources(SOURCE_GLOB):
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name != "submit":
                continue
            arguments = list(node.args) + [kw.value for kw in node.keywords]
            for argument in arguments:
                if not isinstance(argument, ast.Dict):
                    continue
                for key, value in zip(argument.keys, argument.values):
                    if (
                        isinstance(key, ast.Constant)
                        and key.value == "op"
                        and isinstance(value, ast.Constant)
                        and isinstance(value.value, str)
                    ):
                        ops.add(value.value)
    return ops


def handled_ops(text: str) -> set[str]:
    handled = set(re.findall(r'op == "([a-z_0-9]+)"', text))
    # ``elif op in ("a", "b")`` handles several commands on one branch.
    for group in re.findall(r'op in \(([^)]*)\)', text):
        handled |= set(re.findall(r'"([a-z_0-9]+)"', group))
    return handled


def connected_signals() -> set[str]:
    sigs: set[str] = set()
    for _path, text in sources(SOURCE_GLOB):
        # The boundary keeps ``multi_network.toggled.connect`` (a checkbox) from
        # being read as a ``NetworkThread`` signal named ``toggled``.
        sigs |= set(re.findall(r"(?<![A-Za-z0-9_])network\.([a-z_0-9]+)\.connect", text))
    return sigs


def declared_signals(text: str) -> set[str]:
    return set(re.findall(r"^\s+([a-z_0-9]+) = pyqtSignal", text, re.M))


def test_no_timer_handoff_from_a_coroutine() -> None:
    print("\n-- handoff: a coroutine has no event loop to post to --")
    bad = timers_in_coroutines()
    check("no UI coroutine hands work back with a timer", not bad, "; ".join(bad[:4]))


def test_every_submitted_op_is_handled() -> None:
    print("\n-- commands: the thread answers what the UI asks --")
    thread_text = open(THREAD, encoding="utf-8").read()
    handled = handled_ops(thread_text)
    check("the thread handles a command at all", len(handled) > 10, str(len(handled)))
    orphan = sorted(submitted_ops() - handled)
    check("every operation the UI submits is handled", not orphan, ", ".join(orphan[:6]))
    for needed in ("load_contacts", "load_history", "delete_contact"):
        check(f"the restore command {needed!r} is handled", needed in handled)


def test_signals_line_up_both_ways() -> None:
    print("\n-- signals: nothing emitted is left unheard --")
    from PyQt6.QtCore import pyqtSignal

    from finet.network.thread import NetworkThread

    thread_text = open(THREAD, encoding="utf-8").read()
    declared = declared_signals(thread_text)
    connected = connected_signals()
    # ``finished`` is QThread's own signal, not one declared in the class; the
    # hub uses it to close a window that had to wait for a slow shutdown.
    missing = sorted(connected - declared - {"finished"})
    check("every signal the UI connects exists on the thread",
          not missing, ", ".join(missing[:6]))
    unheard = sorted(declared - connected)
    check("every signal the thread emits has a listener",
          not unheard, ", ".join(unheard[:6]))
    for name in ("contacts_loaded", "contact_history"):
        attr = getattr(NetworkThread, name, None)
        check(f"{name} is a real Qt signal", isinstance(attr, pyqtSignal), str(attr))


def test_restore_reaches_the_view_without_a_loop() -> None:
    """The three restore answers arrive as signals, so they cannot be lost."""
    print("\n-- restore: the answers that used to vanish --")
    from finet.ui.servers import ServersView
    from finet.ui.t2t import T2TView

    emits = set(re.findall(r"self\.(contacts_loaded|contact_history|servers_restored)"
                           r"\.emit\(", open(THREAD, encoding="utf-8").read()))
    check("the thread answers all three restore requests",
          emits == {"contacts_loaded", "contact_history", "servers_restored"},
          str(sorted(emits)))
    check("the chat view receives its contacts and its history",
          hasattr(T2TView, "on_contacts_loaded") and hasattr(T2TView, "on_contact_history"))
    check("the rooms view receives its rooms",
          hasattr(ServersView, "on_restored_servers"))
    # The hub must not connect it a second time: every room would be rebuilt twice.
    hub_text = open(os.path.join(UI_DIR, "hub.py"), encoding="utf-8").read()
    check("the hub does not also route the room restore",
          "servers_restored.connect" not in hub_text)


def test_a_closed_loop_swallows_commands() -> None:
    """A GUI timer can fire after the network thread's loop is gone.

    That used to raise ``RuntimeError: Event loop is closed`` inside a Qt slot,
    and PyQt turns an exception in a slot into a process abort — the crash log
    showed it coming from the Fi.Servers refresh timer.
    """
    print("\n-- shutdown: commands posted to a closed loop --")
    import asyncio
    import types

    from finet.network.thread import NetworkThread

    loop = asyncio.new_event_loop()
    loop.close()
    fake = types.SimpleNamespace(
        _loop=loop,
        _queue=types.SimpleNamespace(put_nowait=lambda cmd: None),
    )
    fake._post = types.MethodType(NetworkThread._post, fake)
    submit = types.MethodType(NetworkThread.submit, fake)
    stop = types.MethodType(NetworkThread.stop_network, fake)
    try:
        submit({"op": "refresh_public_servers"})
        stop()
        check("a command submitted after shutdown is dropped, not raised", True)
    except Exception as exc:  # noqa: BLE001 - the whole point is that it must not
        check("a command submitted after shutdown is dropped, not raised", False, repr(exc))
    fake._loop = None
    try:
        submit({"op": "x"})
        check("and so is one submitted before the loop exists", True)
    except Exception as exc:  # noqa: BLE001
        check("and so is one submitted before the loop exists", False, repr(exc))


def test_a_finished_thread_drops_its_loop() -> None:
    """The loop reference must not outlive the thread that ran it.

    ``_loop`` stays configured after ``close()``; every UI guard is written as
    ``if self.network._loop``, so a closed loop left in place looks usable and
    the next slot hands it a coroutine — the abort-on-slot-exception crash.
    """
    print("\n-- shutdown: a finished thread has no loop to hand work to --")
    import types

    from finet.network.thread import NetworkThread

    account = types.SimpleNamespace(nid="thread-cleanup-test", name="thread-cleanup-test")
    thread = NetworkThread(account)

    async def nothing():
        return None

    thread._main = nothing  # type: ignore[method-assign]
    thread.run()
    check("a finished thread has no loop reference", thread._loop is None)
    try:
        thread.submit({"op": "refresh_public_servers"})
        thread.stop_network()
        check("submitting after it finished is dropped, not raised", True)
    except Exception as exc:  # noqa: BLE001 - a raise here is the regression
        check("submitting after it finished is dropped, not raised", False, repr(exc))


def main() -> int:
    test_no_timer_handoff_from_a_coroutine()
    test_every_submitted_op_is_handled()
    test_signals_line_up_both_ways()
    test_restore_reaches_the_view_without_a_loop()
    test_a_closed_loop_swallows_commands()
    test_a_finished_thread_drops_its_loop()
    passed = sum(1 for _l, ok in checks if ok)
    print(f"\n{passed}/{len(checks)} checks passed")
    ok = passed == len(checks)
    print(f"RESULT: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
