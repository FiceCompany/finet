"""Fields: one creation per four hours, measured by internet time.

The rule only means something if the clock is not the device's own.  These
checks pin:

* SNTP reply parsing and the plausibility window;
* the median of two answers, the ten-minute cache, and the honest ``None``
  when no server can be reached (the service then falls back to the local
  clock instead of refusing to create a Field);
* the cooldown itself, including the remaining time and a timestamp that lies
  in the future;
* the timestamp being written only after a Field was actually created.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_field_cooldown.py
"""
from __future__ import annotations

import os
import struct
import sys
import types
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import finet.services.field_service as field_service  # noqa: E402
from finet.core import net_time  # noqa: E402
from finet.services.field_service import (  # noqa: E402
    FIELD_CREATE_COOLDOWN,
    FieldCooldownError,
    FieldService,
)

checks = 0
failed = 0


def check(cond: bool, label: str, detail: str = "") -> bool:
    global checks, failed
    checks += 1
    if cond:
        print(f"  [ok] {label}")
    else:
        failed += 1
        print(f"  [FAIL] {label}{(' :: ' + detail) if detail else ''}")
    return bool(cond)


class Clock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class FakeNetwork:
    def __init__(self) -> None:
        self.submitted: list[dict] = []

    def submit(self, cmd: dict) -> None:
        self.submitted.append(cmd)


class FakeServers:
    def __init__(self) -> None:
        self.joined: list[tuple] = []
        self.active: dict = {}

    def join_field(self, record: dict, room_key: str) -> dict:
        self.joined.append((record, room_key))
        return {"id": str(record.get("field_id")), "room_key": room_key}


def sntp_reply(unix_seconds: float) -> bytes:
    seconds = int(unix_seconds) + net_time.NTP_EPOCH_OFFSET
    fraction = int((unix_seconds % 1) * (1 << 32))
    return b"\x1b" + b"\0" * 39 + struct.pack("!II", seconds, fraction) + b"\0" * 8


def net_time_checks() -> None:
    print("net time")
    payload = sntp_reply(1_700_000_123.5)
    check(abs(net_time.parse_ntp_timestamp(payload) - 1_700_000_123.5) < 0.01,
          "an SNTP reply carries the transmit time")
    check(net_time.parse_ntp_timestamp(b"\0" * 12) is None, "a short reply is refused")
    check(net_time.parse_ntp_timestamp(b"\0" * 48) is None, "a zero timestamp is refused")
    check(net_time.parse_ntp_timestamp(sntp_reply(100)) is None,
          "an implausible year is refused")

    net_time.reset_cache()
    replies = iter([1_700_000_100.0, 1_700_000_101.0])

    def query(_server: str, _timeout: float):
        try:
            return next(replies)
        except StopIteration:
            return None

    value = net_time.internet_time(servers=("a", "b", "c"), query=query)
    check(value is not None and 1_700_000_100 <= value <= 1_700_000_102,
          "two answers produce a median", str(value))
    cached = net_time.internet_time(
        servers=("a",), query=lambda *_a: (_ for _ in ()).throw(RuntimeError("no network"))
    )
    check(cached is not None and abs(cached - value) < 5,
          "a successful answer is cached instead of queried again")
    net_time.reset_cache()
    check(net_time.internet_time(servers=("a", "b"), query=lambda *_a: None) is None,
          "no reachable server means no time, not the local clock")

    offline_calls: list[str] = []

    def offline(server: str, _timeout: float):
        offline_calls.append(server)
        raise RuntimeError("no network")

    net_time.reset_cache()
    net_time.internet_time(servers=("a", "b", "c"), query=offline)
    check(net_time.internet_time(servers=("d",), query=offline) is None,
          "an offline machine still gets a clear refusal")
    check(sorted(offline_calls) == ["a", "b", "c"],
          "a failed lookup is not repeated on the very next click", str(offline_calls))


def service_checks() -> None:
    print("cooldown")
    clock = Clock()
    account = types.SimpleNamespace(nid="nid", name="owner", field_created_ts=0.0)
    net = FakeNetwork()
    servers = FakeServers()
    persisted: list[dict] = []
    original = field_service.update_mutable_profile
    field_service.update_mutable_profile = (
        lambda _account, password, **kwargs: persisted.append({"password": password, **kwargs})
    )
    try:
        fs = FieldService(
            account,
            net,
            servers,
            private_material=b"cooldown-test-material",
            password="secret",
            time_source=clock,
        )
        fs.create_field("First", "", "")
        check(account.field_created_ts == clock.now, "the creation time is recorded")
        check(persisted and persisted[-1].get("field_created_ts") == clock.now,
              "the creation time is saved to the account")

        clock.now += 60 * 60
        try:
            fs.create_field("Too soon", "", "")
            check(False, "a second Field inside four hours is refused")
        except FieldCooldownError as exc:
            check(abs(exc.remaining - 3 * 60 * 60) < 1,
                  "the refusal carries the remaining time", str(exc.remaining))

        account.field_created_ts = clock.now + 60 * 60
        try:
            fs.create_field("From the future", "", "")
            check(False, "a timestamp a little in the future still blocks")
        except FieldCooldownError as exc:
            check(abs(exc.remaining - FIELD_CREATE_COOLDOWN) < 1,
                  "a future timestamp yields a full cooldown", str(exc.remaining))

        account.field_created_ts = clock.now + 10 * 60 * 60
        server = fs.create_field("Clock was wildly ahead", "", "")
        check(bool(server.get("id")),
              "a stamp more than one window ahead is discarded, not a year-long lockout")

        account.field_created_ts = clock.now - FIELD_CREATE_COOLDOWN - 1
        server = fs.create_field("After four hours", "", "")
        check(bool(server.get("id")), "creation works again after four hours")

        account.field_created_ts = 0.0
        fs._time_source = lambda: None
        with patch.object(field_service.time, "time", clock):
            server = fs.create_field("Offline", "", "")
            check(bool(server.get("id")),
                  "creation works when internet time is unavailable")
            check(account.field_created_ts == clock.now,
                  "the offline creation is stamped with the local clock")
            try:
                fs.create_field("Offline again", "", "")
                check(False, "the offline cooldown still applies")
            except FieldCooldownError as exc:
                check(abs(exc.remaining - FIELD_CREATE_COOLDOWN) < 1,
                      "offline creation still waits the full window", str(exc.remaining))

        account.field_created_ts = 0.0
        fs._time_source = clock
        before = account.field_created_ts
        try:
            fs.create_field("   ", "", "")
        except ValueError as exc:
            check(str(exc) == "empty-name", "an empty name is still rejected first")
        check(account.field_created_ts == before, "a rejected create records nothing")
    finally:
        field_service.update_mutable_profile = original


def meter_checks() -> None:
    print("cooldown meter")
    clock = Clock()
    account = types.SimpleNamespace(nid="nid", name="owner", field_created_ts=0.0)
    fs = FieldService(
        account, FakeNetwork(), FakeServers(),
        private_material=b"meter-test-material", time_source=clock,
    )
    check(fs.cooldown_remaining() == 0.0, "no prior creation means no cooldown")
    account.field_created_ts = clock.now
    check(abs(fs.cooldown_remaining() - FIELD_CREATE_COOLDOWN) < 1,
          "right after creating, the full window remains", str(fs.cooldown_remaining()))
    clock.now += 60 * 60
    check(abs(fs.cooldown_remaining() - 3 * 60 * 60) < 1,
          "the meter counts down with network time", str(fs.cooldown_remaining()))
    account.field_created_ts = clock.now + 60 * 60
    check(abs(fs.cooldown_remaining() - FIELD_CREATE_COOLDOWN) < 1,
          "a nearby future timestamp clamps to a full window, never negative")
    account.field_created_ts = clock.now + 10 * 60 * 60
    check(fs.cooldown_remaining() == 0.0,
          "a wildly future stamp is treated as clock skew, not a permanent lock")
    account.field_created_ts = clock.now - FIELD_CREATE_COOLDOWN - 5
    check(fs.cooldown_remaining() == 0.0, "an expired window reads as ready")
    account.field_created_ts = clock.now
    fs._time_source = lambda: None
    with patch.object(field_service.time, "time", clock):
        check(abs(fs.cooldown_remaining() - FIELD_CREATE_COOLDOWN) < 1,
              "offline, the meter counts down on the local clock")
        clock.now += 60 * 60
        check(abs(fs.cooldown_remaining() - 3 * 60 * 60) < 1,
              "the offline meter advances with time", str(fs.cooldown_remaining()))


def ui_checks() -> None:
    print("tab")
    from finet.ui.fields import _remaining_text

    text = _remaining_text(3 * 60 * 60 + 12 * 60)
    check("3" in text and "12" in text and "{" not in text,
          "the remaining time is a readable caption", text)


def main() -> int:
    net_time_checks()
    service_checks()
    meter_checks()
    ui_checks()
    print(f"{checks - failed}/{checks} checks passed")
    print("RESULT: PASS" if not failed else "RESULT: FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
