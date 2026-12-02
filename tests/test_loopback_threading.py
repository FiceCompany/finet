"""System audio must be opened, read and closed on one thread.

The crash this file guards against never produced a Python traceback: the
client died inside the audio driver with "Windows fatal exception: access
violation", and ``finet-crash.log`` only showed idle ``_status_worker`` threads
plus a faulting thread with ``<no Python frame>``.  The cause was apartment
affinity — a WASAPI recorder created on the Qt thread (or enumerated on one
thread and read on another) is used outside its COM apartment, and the damage
surfaces later as a native fault.

So these checks are about *where* the work happens, not what it returns:

* ``open_loopback`` must never create a device on the caller's thread;
* ``read`` and ``close`` must run on the audio thread as well;
* a wedged or vanished worker must degrade to "no audio", never raise.

Run: PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_loopback_threading.py
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np

from finet.network.webrtc import loopback as lb

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    suffix = f"  ({detail})" if detail else ""
    print(f"  [{'ok' if passed else 'FAIL'}] {label}{suffix}")


class _FakeReader:
    """Records the thread that touched the device, like the real one would."""

    def __init__(self, samplerate: int, channels: int) -> None:
        self.name = "Fake Loopback"
        self.samplerate = int(samplerate)
        self.channels = int(channels)
        self.opened_on = threading.current_thread().name
        self.reads_on: list[str] = []
        self.closed_on = ""

    def read(self, frames: int):
        self.reads_on.append(threading.current_thread().name)
        return np.zeros((int(frames), self.channels), dtype=np.float32)

    def close(self) -> None:
        self.closed_on = threading.current_thread().name


#: Every fake "device" the patched opener built, newest last.  A factory (not a
#: ready-made object) matters: the whole point is *which thread constructs it*.
_open_calls: list[_FakeReader] = []


def _fake_open(rate: int, channels: int) -> _FakeReader:
    reader = _FakeReader(rate, channels)
    _open_calls.append(reader)
    return reader


def test_open_never_touches_the_device() -> None:
    print("\n-- system audio: the device is opened on the audio thread --")
    reader = lb.open_loopback(samplerate=48000, channels=2)
    check("a reader is returned", reader is not None)
    if reader is None:
        return
    monkeypatch_reader = _open_calls[-1]
    check(
        "opening happened on the audio thread",
        monkeypatch_reader.opened_on == lb._STATUS_THREAD_NAME,
        monkeypatch_reader.opened_on,
    )
    check("the caller never opened the device", monkeypatch_reader.opened_on != threading.current_thread().name)
    check("the proxy reports the device name", reader.name == "Fake Loopback", reader.name)
    check("the proxy reports rate and channels", (reader.samplerate, reader.channels) == (48000, 2))

    data = reader.read(960)
    check("a read returns audio", data is not None and getattr(data, "shape", (0,))[0] == 960)
    check(
        "the read happened on the audio thread",
        monkeypatch_reader.reads_on == [lb._STATUS_THREAD_NAME],
        str(monkeypatch_reader.reads_on[:3]),
    )

    # A read from the same thread the pump thread would use must still land on
    # the audio thread — that is the whole point.
    result: list[str] = []

    def pump() -> None:
        reader.read(480)
        result.append("done")

    worker = threading.Thread(target=pump, name="finet-system-audio")
    worker.start()
    worker.join(5)
    check("a read from the pump thread completes", result == ["done"])
    check(
        "and it is still serviced by the audio thread",
        len(monkeypatch_reader.reads_on) == 2
        and set(monkeypatch_reader.reads_on) == {lb._STATUS_THREAD_NAME},
        str(monkeypatch_reader.reads_on),
    )

    reader.close()
    check(
        "closing happens on the audio thread too",
        monkeypatch_reader.closed_on == lb._STATUS_THREAD_NAME,
        monkeypatch_reader.closed_on,
    )
    reader.close()
    check("closing twice is harmless", True)


def test_read_after_close_is_quiet() -> None:
    print("\n-- system audio: a closed reader stops without raising --")
    fake = _FakeReader(48000, 2)
    lb._open_here = lambda rate, channels: fake  # type: ignore[assignment]
    reader = lb.open_loopback()
    check("a reader is returned", reader is not None)
    if reader is None:
        return
    reader.close()
    check("reading after close returns nothing", reader.read(480) is None)
    lb._open_here = _real_open_here  # type: ignore[assignment]


def test_missing_device_is_not_an_error() -> None:
    print("\n-- system audio: no endpoint, no exception --")
    lb._open_here = lambda rate, channels: None  # type: ignore[assignment]
    check("an unavailable device returns None", lb.open_loopback() is None)
    lb._open_here = _real_open_here  # type: ignore[assignment]


def test_dead_worker_degrades(monkeypatch_timeout: float = 0.2) -> None:
    print("\n-- system audio: a wedged audio thread costs a note, not a hang --")
    fake = _FakeReader(48000, 2)
    lb._open_here = lambda rate, channels: fake  # type: ignore[assignment]
    reader = lb.open_loopback()
    check("a reader is returned", reader is not None)
    if reader is None:
        lb._open_here = _real_open_here  # type: ignore[assignment]
        return
    # Stop the worker while a proxy still holds it: nothing may raise.
    old_timeout = lb._READ_TIMEOUT
    lb._READ_TIMEOUT = monkeypatch_timeout
    lb._status_jobs.put(None)
    deadline = time.monotonic() + 2.0
    while lb._status_thread is not None and lb._status_thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    started = time.monotonic()
    data = reader.read(480)
    elapsed = time.monotonic() - started
    check("a read on a stopped worker returns nothing", data is None)
    check("and it gives up quickly", elapsed < 3.0, f"{elapsed:.2f}s")
    reader.close()
    check("closing on a stopped worker also returns quietly", True)
    lb._READ_TIMEOUT = old_timeout
    lb._open_here = _real_open_here  # type: ignore[assignment]


def test_real_device_if_present() -> None:
    print("\n-- system audio: the real endpoint, opened and read end to end --")
    status = lb.system_audio_status()
    print(f"  (status: {status})")
    if not status.get("available"):
        print("  [skip] this machine has no loopback endpoint")
        return
    reader = lb.open_loopback(samplerate=48000, channels=2)
    check("the real device opens", reader is not None)
    if reader is None:
        return
    data = reader.read(960)
    ok = data is not None and getattr(data, "shape", (0,))[0] > 0
    check("it produces frames", ok, str(getattr(data, "shape", None)))
    if ok:
        check("frames are float audio", str(getattr(data, "dtype", "")) == "float32", str(getattr(data, "dtype", None)))
    reader.close()
    check("it closes cleanly", True)
    # A second open must work too: the first recorder was released, not leaked.
    again = lb.open_loopback(samplerate=48000, channels=2)
    check("it can be reopened", again is not None)
    if again is not None:
        again.close()


_real_open_here = lb._open_here


def main() -> int:
    print("== loopback threading: WASAPI stays in one apartment ==")
    lb._open_here = _fake_open  # type: ignore[assignment]
    test_open_never_touches_the_device()
    test_read_after_close_is_quiet()
    test_missing_device_is_not_an_error()
    test_dead_worker_degrades()
    lb._open_here = _real_open_here  # type: ignore[assignment]
    test_real_device_if_present()
    passed = sum(1 for _, ok in checks if ok)
    print(f"\n{passed}/{len(checks)} checks passed")
    if passed != len(checks):
        print("FAILED:")
        for label, ok in checks:
            if not ok:
                print(f"  - {label}")
        print("RESULT: FAIL")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
