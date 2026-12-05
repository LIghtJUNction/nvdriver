#!/usr/bin/env python3
"""Exercise dev_reload.sh with fake sysfs, procfs, devices and privileged tools.

Usage: python3 tools/test_dev_reload_gate.py [tools/dev_reload.sh]

The production shell script runs unchanged apart from relocating /sys/, /proc/
and /dev/ into a temporary directory. Its companion scripts and privileged
commands are fixtures. No real sudo, service or kernel-module command is run.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


BDF = "0000:01:00.0"
SOURCE = Path(__file__).resolve().parents[1] / "tools" / "dev_reload.sh"

# One executable serves the fake privileged commands. Every filesystem mutation
# below names a fixed fixture path or first verifies containment in the fixture.
FIXTURE = r'''
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

root = Path(os.environ["NV_RELOAD_FIXTURE_ROOT"]).resolve()
case = os.environ["NV_RELOAD_FIXTURE_CASE"]
bdf = "0000:01:00.0"
driver = root / "sys/bus/pci/drivers/nvidia_rs"
device = driver / bdf

def record(event):
    with (root / "events.jsonl").open("a") as f:
        f.write(json.dumps(event) + "\n")

def refuse(message):
    record("fixture_refusal:" + message)
    print("fixture refused: " + message, file=sys.stderr)
    return 97

def inside(path):
    result = Path(path).resolve()
    if not result.is_relative_to(root):
        raise RuntimeError("path outside fixture: " + str(path))
    return result

def run(name, args):
    if name == "sudo":
        if args[:1] == ["-n"]:
            args = args[1:]
        if not args or args[0] not in {"timeout", "true", "cat", "ls", "bash", "journalctl", "systemctl"}:
            return refuse("sudo arguments " + repr(args))
        return run(args[0], args[1:])
    if name == "true":
        return 0
    if name == "timeout":
        if len(args) < 4 or args[:2] != ["-k", "5"] or args[2] not in {"30", "60"}:
            return refuse("timeout arguments " + repr(args))
        if args[3] not in {"systemctl", "sh", "rmmod"}:
            return refuse("timeout command " + repr(args[3:]))
        return run(args[3], args[4:])
    if name in {"cat", "ls"}:
        if name == "ls" and case == "holder_inspection_failure":
            return 1
        paths = args[1:] if name == "ls" and args[:1] == ["-l"] else args
        if not paths:
            return refuse("missing read path")
        for path in paths:
            inside(path)
        return subprocess.run([str(root / "bin" / name), *args], check=False).returncode
    if name == "bash":
        if args != ["tools/bind_dev_nodes.sh", "--unbind"]:
            return refuse("bash arguments " + repr(args))
        return subprocess.run([str(root / "bin/sh"), *args], cwd=root, check=False).returncode
    if name == "systemctl":
        if args == ["show", "-p", "LoadState", "--value", "nvidia-persistenced"]:
            print("not-found" if case == "missing_service" else "loaded")
            return 0
        if args == ["is-active", "--quiet", "nvidia-persistenced"]:
            return int(case == "missing_service")
        if args in (["stop", "nvidia-persistenced"], ["start", "nvidia-persistenced"]):
            record("service_" + args[0])
            return 5 if case == "service_stop_failure" and args[0] == "stop" else 0
        return refuse("systemctl arguments " + repr(args))
    if name == "mountpoint":
        if len(args) != 2 or args[0] != "-q" or inside(args[1]) != root / "dev/nvidiactl":
            return refuse("mountpoint arguments " + repr(args))
        return 0
    if name == "journalctl":
        print("fixture kernel log")
        return 0
    if name == "fixture-step":
        if args == ["health", "pre"]:
            record("health_pre")
            return 1 if case == "health_failure" else 0
        if args == ["health", "pre-unbind", bdf]:
            record("health_pre_unbind")
            return 1 if case == "health_pre_unbind_failure" else 0
        if args == ["alias", "--unbind"]:
            record("alias_unbind")
            (root / "dev/nvidiactl").unlink()
            return 0
        return refuse("fixture step " + repr(args))
    if name == "sh":
        if len(args) == 4 and args[:3] == ["-c", 'printf "1\\n" > "$1"', "sh"]:
            if inside(args[3]) != inside(device / "prepare_reload"):
                return refuse("unexpected prepare path")
            record("prepare")
            if case in {"prepare_failure", "prepare_refused"}:
                return 5
            if case == "prepare_timeout":
                return 124
            result = subprocess.run([str(root / "bin/sh"), *args], check=False).returncode
            if result == 0:
                record("prepare_complete")
            return result
        if len(args) == 5 and args[:3] == ["-c", 'printf "%s\\n" "$1" > "$2"', "sh"]:
            if args[3] != bdf or inside(args[4]) != driver / "unbind":
                return refuse("unexpected unbind target")
            record("unbind")
            result = subprocess.run([str(root / "bin/sh"), *args], check=False).returncode
            if result == 0:
                device.unlink()
            return result
        return refuse("shell payload " + repr(args))
    if name == "rmmod":
        if args in (["nvidia_rs_drm"], ["nvidia_rs_modeset"]):
            module = args[0]
            record("rmmod_" + module)
            if case == "drm_timeout" and module == "nvidia_rs_drm":
                return 124
            shutil.rmtree(root / "sys/module" / module)
            return 0
        if args != ["nvidia_rs"] or device.exists():
            return refuse("rmmod before unbind or wrong module")
        record("rmmod")
        shutil.rmtree(root / "sys/module/nvidia_rs")
        return 0
    return refuse("unexpected command " + name)

try:
    sys.exit(run(Path(sys.argv[0]).name, sys.argv[1:]))
except Exception as error:
    sys.exit(refuse(str(error)))
'''


class ReloadGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="nv-reload-gate-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        # Literal path relocation must remain valid in the script's unquoted
        # variable assignments as well as its quoted filenames.
        self.assertRegex(str(self.root), r"^[A-Za-z0-9_./-]+$")
        for name in ("tools", "bin", "dev", "proc/123/fd", "sys/module/nvidia_rs/parameters"):
            (self.root / name).mkdir(parents=True)
        self.driver = self.root / "sys/bus/pci/drivers/nvidia_rs"
        self.driver.mkdir(parents=True)
        self.device = self.root / "sys/bus/pci/devices" / BDF
        self.device.mkdir(parents=True)
        (self.driver / BDF).symlink_to(self.device, target_is_directory=True)
        (self.device / "device").write_text("0x28a0\n")
        (self.device / "prepare_reload").write_text("")
        (self.driver / "unbind").write_text("")
        (self.root / "sys/module/nvidia_rs/initstate").write_text("live\n")
        (self.root / "proc/123/comm").write_text("cuda-holder\n")
        (self.root / "dev/nvidiactl").write_text("fixture alias\n")

        source = SOURCE.read_text()
        # Fail closed if a future version bypasses PATH with a system executable.
        executable_lines = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
        self.assertIsNone(re.search(r"/(?:usr/)?s?bin/", executable_lines), "absolute executable needs a fixture")
        for name in ("sys", "proc", "dev"):
            source = source.replace(f"/{name}/", f"{self.root}/{name}/")
        (self.root / "tools/dev_reload.sh").write_text(source)
        (self.root / "tools/dev_health.sh").write_text('#!/bin/sh\nexec fixture-step health "$@"\n')
        (self.root / "tools/bind_dev_nodes.sh").write_text('#!/bin/sh\nexec fixture-step alias "$@"\n')

        fixture = self.root / "fixture.py"
        fixture.write_text(f"#!{sys.executable}\n" + FIXTURE)
        fixture.chmod(0o700)
        for name in ("sudo", "timeout", "systemctl", "mountpoint", "journalctl", "rmmod", "fixture-step"):
            (self.root / "bin" / name).symlink_to(fixture)
        # Only explicit, nonprivileged shell/read utilities reach the host.
        for name in ("sh", "dirname", "date", "grep", "cat", "ls", "sed", "tail"):
            command = shutil.which(name)
            if command is None:
                self.fail(f"required utility unavailable: {name}")
            (self.root / "bin" / name).symlink_to(command)

    def run_case(self, case: str, *options: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        result = subprocess.run(
            [str(self.root / "bin/sh"), "tools/dev_reload.sh", *options, "--unload-only"],
            cwd=self.root,
            env={
                "PATH": str(self.root / "bin"),
                "LC_ALL": "C",
                "PYTHONNOUSERSITE": "1",
                "NV_RS_DEV_RELOAD_BDF": BDF,
                "NV_RELOAD_FIXTURE_ROOT": str(self.root),
                "NV_RELOAD_FIXTURE_CASE": case,
            },
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        log = self.root / "events.jsonl"
        events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        self.assertFalse(
            [event for event in events if event.startswith("fixture_refusal:")],
            f"unexpected fixture operation: {events}\n{result.stdout}{result.stderr}",
        )
        return result, events

    def assert_bound(self, events: list[str]) -> None:
        self.assertTrue((self.driver / BDF).is_symlink())
        self.assertTrue((self.root / "sys/module/nvidia_rs").is_dir())
        self.assertEqual((self.root / "dev/nvidiactl").read_text(), "fixture alias\n")
        self.assertEqual((self.driver / "unbind").read_text(), "")
        self.assertTrue({"alias_unbind", "unbind", "rmmod"}.isdisjoint(events), events)

    def test_unified_ada_prepares_before_unbind_and_unload(self) -> None:
        self.assertFalse((self.root / "sys/module/nvidia_rs/parameters/experimental_r620_ada").exists())
        result, events = self.run_case("success")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "prepare", "prepare_complete", "alias_unbind", "unbind", "rmmod"])
        self.assertEqual((self.device / "prepare_reload").read_text(), "1\n")
        self.assertEqual((self.driver / "unbind").read_text(), BDF + "\n")
        self.assertFalse((self.driver / BDF).exists())
        self.assertFalse((self.root / "sys/module/nvidia_rs").exists())

    def test_missing_persistence_unit_allows_reload(self) -> None:
        result, events = self.run_case("missing_service")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "prepare", "prepare_complete", "alias_unbind", "unbind", "rmmod"])

    def test_installed_service_stop_failure_preserves_driver(self) -> None:
        result, events = self.run_case("service_stop_failure")
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop"])
        self.assert_bound(events)

    def test_missing_attribute_refuses_ada_unbind(self) -> None:
        (self.device / "prepare_reload").unlink()
        result, events = self.run_case("missing_attribute")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no firmware shutdown gate", result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre"])
        self.assert_bound(events)

    def test_prepare_failure_keeps_binding_and_aliases(self) -> None:
        result, events = self.run_case("prepare_failure")
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "prepare"])
        self.assert_bound(events)

    def test_prepare_timeout_keeps_binding_and_aliases(self) -> None:
        result, events = self.run_case("prepare_timeout")
        self.assertEqual(result.returncode, 124, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "prepare"])
        self.assert_bound(events)

    def test_prepare_refusal_with_open_admission_restores_the_service(self) -> None:
        (self.device / "prepare_reload_state").write_text("open\n")
        result, events = self.run_case("prepare_refused")
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "prepare", "service_start"])
        self.assert_bound(events)

    def test_holder_refuses_prepare_and_restores_service(self) -> None:
        (self.root / "dev/nvidia-rs0").write_text("")
        (self.root / "proc/123/fd/7").symlink_to(self.root / "dev/nvidia-rs0")
        result, events = self.run_case("holder")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cuda-holder", result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "service_start"])
        self.assert_bound(events)

    def test_display_modules_stop_before_firmware_shutdown(self) -> None:
        for module in ("nvidia_rs_drm", "nvidia_rs_modeset"):
            (self.root / "sys/module" / module).mkdir()
        result, events = self.run_case("display")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            events,
            ["health_pre", "health_pre_unbind", "service_stop", "rmmod_nvidia_rs_drm", "rmmod_nvidia_rs_modeset",
             "prepare", "prepare_complete", "alias_unbind", "unbind", "rmmod"],
        )

    def test_display_unload_timeout_leaves_firmware_and_binding_in_place(self) -> None:
        (self.root / "sys/module/nvidia_rs_drm").mkdir()
        result, events = self.run_case("drm_timeout")
        self.assertEqual(result.returncode, 124, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "rmmod_nvidia_rs_drm"])
        self.assert_bound(events)
        self.assertEqual((self.device / "prepare_reload").read_text(), "")

    def test_check_passes_without_stopping_the_service(self) -> None:
        result, events = self.run_case("check", "--check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Reload preflight passed", result.stdout)
        self.assertEqual(events, ["health_pre"])
        self.assert_bound(events)
        self.assertEqual((self.device / "prepare_reload").read_text(), "")

    def test_check_reports_current_device_holder_without_stopping_the_service(self) -> None:
        node = self.root / "dev/nvidiactl"
        (self.root / "proc/123/fd/7").symlink_to(node)
        result, events = self.run_case("check", "--check")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("123 cuda-holder", result.stdout)
        self.assertIn(str(node), result.stdout)
        self.assertEqual(events, ["health_pre"])
        self.assert_bound(events)
        self.assertEqual((self.device / "prepare_reload").read_text(), "")

    def test_pre_unbind_failure_precedes_service_or_display_changes(self) -> None:
        (self.root / "sys/module/nvidia_rs_drm").mkdir()
        result, events = self.run_case("health_pre_unbind_failure")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(events, ["health_pre", "health_pre_unbind"])
        self.assert_bound(events)

    def test_inspection_failure_restores_service_without_preparing(self) -> None:
        result, events = self.run_case("holder_inspection_failure")
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot inspect device holders", result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "service_start"])
        self.assert_bound(events)

    def test_failed_preflight_does_not_prepare_or_stop_service(self) -> None:
        result, events = self.run_case("health_failure")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("health check failed", result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre"])
        self.assert_bound(events)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("script", nargs="?", type=Path, default=SOURCE)
    args = parser.parse_args()
    SOURCE = args.script.resolve()
    if not SOURCE.is_file():
        parser.error(f"production script not found: {SOURCE}")
    unittest.main(argv=[sys.argv[0]], verbosity=2)
