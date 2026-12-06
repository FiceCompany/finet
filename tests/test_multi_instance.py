"""Several Fi.Net clients on one machine.

`main.py --profile NAME` must give a launch its own data folder (accounts,
database, downloads) and its own instance marker; a second plain launch must
fall back to the next free `profiles/devN` instead of being refused, in a
packaged build as well as in a source checkout.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    print(f"  [{'ok' if passed else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))


def load_launcher():
    spec = importlib.util.spec_from_file_location("finet_launcher", ROOT / "main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def test_arguments(launcher) -> None:
    print("\n-- profile argument --")
    args = ["--profile", "second", "--style", "fusion"]
    value, present = launcher._take_profile_arg(args)
    check("--profile NAME is recognised", present and value == "second", repr(value))
    check("Qt is left with the other arguments", args == ["--style", "fusion"], str(args))

    args = ["--profile=alpha", "-x"]
    value, present = launcher._take_profile_arg(args)
    check("--profile=NAME is recognised", present and value == "alpha", repr(value))
    check("the equals form is removed too", args == ["-x"], str(args))

    args = ["--profile"]
    value, present = launcher._take_profile_arg(args)
    check("a missing value is reported, not silently ignored", present and value == "", repr(value))
    check("the dangling flag is removed", args == [], str(args))

    args = ["--port", "9400"]
    value, present = launcher._take_profile_arg(args)
    check("unrelated arguments are untouched", not present and args == ["--port", "9400"], str(args))

    name = launcher._profile_name("../evil/../../x")
    check(
        "a profile name cannot escape the profiles folder",
        name and "/" not in name and "\\" not in name and ".." not in name,
        repr(name),
    )
    check("an unusable name is rejected", launcher._profile_name("../..") == "", repr(launcher._profile_name("../..")))


def test_explicit_profile(launcher) -> None:
    print("\n-- explicit profile --")
    saved = {key: os.environ.get(key) for key in ("FINET_DATA_DIR", "FINET_PROFILE")}
    try:
        os.environ.pop("FINET_DATA_DIR", None)
        os.environ.pop("FINET_PROFILE", None)
        launcher._apply_profile(["--profile", "unit-test"])
        expected = launcher._profile_root("unit-test")
        check(
            "the profile becomes the data root",
            os.environ.get("FINET_DATA_DIR") == str(expected),
            str(os.environ.get("FINET_DATA_DIR")),
        )
        check(
            "profiles live in their own folder",
            expected.parent == launcher.PROFILES_DIR,
            str(expected.parent),
        )

        os.environ.pop("FINET_DATA_DIR", None)
        os.environ["FINET_PROFILE"] = "from-env"
        launcher._apply_profile([])
        check(
            "FINET_PROFILE works for shortcuts",
            os.environ.get("FINET_DATA_DIR") == str(launcher._profile_root("from-env")),
            str(os.environ.get("FINET_DATA_DIR")),
        )

        os.environ.pop("FINET_DATA_DIR", None)
        try:
            launcher._apply_profile(["--profile", "../.."])
        except SystemExit as exc:
            rejected = exc.code == 2
        else:
            rejected = False
        check("an invalid explicit profile stops the launch", rejected)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_auto_profile(launcher) -> None:
    print("\n-- automatic second client --")
    saved = {
        key: os.environ.get(key)
        for key in ("FINET_DATA_DIR", "FINET_PROFILE", "FINET_NO_INSTANCE_LOCK", "FINET_SMOKE")
    }
    original = launcher._profile_is_busy
    original_frozen = launcher._is_frozen
    try:
        for key in saved:
            os.environ.pop(key, None)

        launcher._profile_is_busy = lambda root: False
        launcher._apply_profile([])
        check("the first launch keeps the default folder", "FINET_DATA_DIR" not in os.environ)

        launcher._profile_is_busy = lambda root: Path(root) == launcher.ROOT or Path(root).name in ("dev2", "dev3")
        launcher._apply_profile([])
        check(
            "a second launch gets the next free dev profile",
            os.environ.get("FINET_DATA_DIR") == str(launcher._profile_root("dev4")),
            str(os.environ.get("FINET_DATA_DIR")),
        )

        # A real launch is a fresh process, so drop the previous decision.
        os.environ.pop("FINET_DATA_DIR", None)
        launcher._profile_is_busy = lambda root: True
        launcher._apply_profile([])
        check("with every slot taken isolation is skipped, not started twice", "FINET_DATA_DIR" not in os.environ)

        # Packaged builds use the same path: a second double-click must open a
        # second window, not show the old "already running" refusal.
        os.environ.pop("FINET_DATA_DIR", None)
        launcher._is_frozen = lambda: True
        launcher._profile_is_busy = lambda root: Path(root) == launcher.ROOT
        launcher._apply_profile([])
        check(
            "a packaged second launch is isolated, not refused",
            os.environ.get("FINET_DATA_DIR") == str(launcher._profile_root("dev2")),
            str(os.environ.get("FINET_DATA_DIR")),
        )
    finally:
        launcher._profile_is_busy = original
        launcher._is_frozen = original_frozen
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_profile_picker(launcher) -> None:
    print("\n-- profile picker --")
    picked = launcher._pick_test_profile(lambda root: Path(root).name != "dev2")
    check("the first free slot is dev2", picked is not None and picked[0] == "dev2", str(picked))
    check("all slots occupied means none", launcher._pick_test_profile(lambda _root: True) is None)


def test_profile_probe(launcher) -> None:
    print("\n-- profile probe --")
    from finet.core.instance_lock import acquire

    with tempfile.TemporaryDirectory() as tmp:
        fresh = Path(tmp) / "dev2"
        check("a folder that does not exist yet is free", not launcher._profile_is_busy(fresh))
        check("probing created the folder", fresh.is_dir())

        lock, status = acquire(fresh)
        check(
            "a held profile folder is busy",
            status == "ok" and launcher._profile_is_busy(fresh),
            status,
        )
        if lock is not None:
            lock.unlock()
        check("a released profile folder is free again", not launcher._profile_is_busy(fresh))


def test_locks_are_independent() -> None:
    print("\n-- independent locks --")
    from finet.core.instance_lock import acquire

    with tempfile.TemporaryDirectory() as tmp:
        main_root = Path(tmp) / "main"
        dev_root = Path(tmp) / "dev2"
        main_root.mkdir()
        dev_root.mkdir()
        first, first_status = acquire(main_root)
        second, second_status = acquire(dev_root)
        check("the default profile locks its folder", first_status == "ok" and first is not None, first_status)
        check(
            "a second profile locks its own folder at the same time",
            second_status == "ok" and second is not None,
            second_status,
        )
        if first is not None:
            first.unlock()
        if second is not None:
            second.unlock()


def main() -> int:
    launcher = load_launcher()
    test_arguments(launcher)
    test_explicit_profile(launcher)
    test_auto_profile(launcher)
    test_profile_picker(launcher)
    test_profile_probe(launcher)
    test_locks_are_independent()

    failed = [label for label, passed in checks if not passed]
    for label in failed:
        print(f"FAILED: {label}")
    print(f"\n{sum(1 for _l, p in checks if p)}/{len(checks)} checks passed")
    print("RESULT:", "PASS" if not failed else "FAIL")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
