#!/usr/bin/env python3
"""Check stock swap/restore's compatibility stop before any fake driver action."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SOURCE = Path(__file__).resolve().parent / "ioctl_capture/capture_stock.sh"

FIXTURE = r'''
import json
import os
from pathlib import Path
import sys
import time

root = Path(os.environ["NV_RESTORE_FIXTURE_ROOT"])
name = Path(sys.argv[0]).name
args = sys.argv[1:]
if name == "fixture.py":
    name = args.pop(0)
with (root / "events.jsonl").open("a") as stream:
    stream.write(json.dumps([name, *args]) + "\n")
if name == "modinfo":
    assert args == ["-p", "kernel-open/nvidia_rs.ko"]
    if os.environ.get("NV_RESTORE_FIXTURE_METADATA_ERROR"):
        sys.exit(1)
    print(os.environ["NV_RESTORE_FIXTURE_PARAMETERS"])
    sys.exit(0)
if name == "reload":
    status = int(os.environ.get("NV_RESTORE_FIXTURE_RELOAD", "0"))
    state = os.environ.get("NV_RESTORE_FIXTURE_CORE", "")
    if state:
        core = root / "sys/module/nvidia_rs"
        core.mkdir(exist_ok=True)
        (core / "initstate").write_text(state + "\n")
    sys.exit(status)
if name == "health":
    sys.exit(int(os.environ.get("NV_RESTORE_FIXTURE_HEALTH", "0")))
if name == "sudo" and args[:1] == ["udevadm"]:
    sys.exit(int(os.environ.get("NV_RESTORE_FIXTURE_TRIGGER", "0")))
if name in ("sudo", "sync"):
    sys.exit(0)
if name == "sleep":
    time.sleep(0.01)
    sys.exit(0)
sys.exit("unexpected fixture invocation: " + name)
'''


class RestorePreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="nv-restore-preflight-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for directory in ("tools/ioctl_capture", "bin", "kernel-open", "stock", "dev",
                          "sys/module/nvidia", "sys/module/nvidia_uvm",
                          "sys/bus/pci/devices/0000:01:00.0", "proc/driver/nvidia"):
            (self.root / directory).mkdir(parents=True)
        source = SOURCE.read_text()
        for area in ("sys", "proc", "dev"):
            source = source.replace(f"/{area}/", str(self.root / area) + "/")
        (self.root / "tools/ioctl_capture/capture_stock.sh").write_text(source)
        (self.root / "fixture.py").write_text(FIXTURE)
        for script, action in (("tools/dev_health.sh", "health"), ("tools/dev_reload.sh", "reload")):
            (self.root / script).write_text(f'#!/bin/sh\nexec python3 fixture.py {action} "$@"\n')
        for name in ("modinfo", "sudo", "sync", "sleep"):
            executable = self.root / "bin" / name
            executable.write_text(f"#!{sys.executable}\n" + FIXTURE)
            executable.chmod(0o755)
        for name in ("sh", "dirname", "mkdir", "cat", "grep", "ls"):
            executable = shutil.which(name)
            self.assertIsNotNone(executable)
            (self.root / "bin" / name).symlink_to(executable)
        (self.root / "bin/python3").symlink_to(sys.executable)
        for filename in ("kernel-open/nvidia_rs.ko", "stock/nvidia.ko", "stock/nvidia-uvm.ko", "dev/nvidia0"):
            (self.root / filename).write_text("unchanged fixture\n")
        pci = self.root / "sys/bus/pci/devices/0000:01:00.0"
        (pci / "vendor").write_text("0x10de\n")
        (pci / "class").write_text("0x030200\n")
        (self.root / "proc/driver/nvidia/version").write_text("fixture stock version\n")

    def run_case(self, action, parameters="rm_api:client ABI\n", metadata_error=False, extra=(), fixture_env=None):
        env = {"PATH": str(self.root / "bin"), "LC_ALL": "C", "PYTHONNOUSERSITE": "1",
               "NV_RESTORE_FIXTURE_ROOT": str(self.root),
               "NV_RESTORE_FIXTURE_PARAMETERS": parameters,
               "NV_RS_DEV_RELOAD_BDF": "0000:01:00.0", "STOCK_SRC": str(self.root / "stock")}
        if fixture_env:
            env.update(fixture_env)
        if metadata_error:
            env["NV_RESTORE_FIXTURE_METADATA_ERROR"] = "1"
        result = subprocess.run([str(self.root / "bin/sh"), "tools/ioctl_capture/capture_stock.sh", action, *extra],
                                cwd=self.root, env=env, capture_output=True, text=True, timeout=10)
        log = self.root / "events.jsonl"
        events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return result, events

    def assert_no_driver_action(self, events):
        self.assertFalse([entry for entry in events if entry[0] in ("reload", "sudo", "sync")], events)
        self.assertEqual((self.root / "kernel-open/nvidia_rs.ko").read_text(), "unchanged fixture\n")
        self.assertEqual((self.root / "dev/nvidia0").read_text(), "unchanged fixture\n")

    def test_unified_restore_refuses_before_cache_or_driver_changes(self):
        result, events = self.run_case("restore")
        self.assertEqual(result.returncode, 2)
        self.assertIn("unified R580 candidate", result.stderr)
        self.assert_no_driver_action(events)

    def test_unified_swap_refuses_before_leaving_current_driver(self):
        result, events = self.run_case("swap")
        self.assertEqual(result.returncode, 2)
        self.assertIn("refusing R620 restore", result.stderr)
        self.assert_no_driver_action(events)

    def test_unreadable_metadata_refuses_before_changes(self):
        result, events = self.run_case("restore", metadata_error=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("cannot inspect", result.stderr)
        self.assert_no_driver_action(events)

    def test_description_mention_is_not_a_supported_parameter(self):
        result, events = self.run_case("restore", parameters="rm_api:replacement for experimental_r620_ada: (uint)\n")
        self.assertEqual(result.returncode, 2)
        self.assert_no_driver_action(events)

    def test_missing_candidate_blocks_swap_before_unload(self):
        (self.root / "kernel-open/nvidia_rs.ko").unlink()
        result, events = self.run_case("swap")
        self.assertEqual(result.returncode, 2)
        self.assertIn("before switching drivers", result.stderr)
        self.assertFalse([entry for entry in events if entry[0] in ("reload", "sudo", "sync")])

    def test_legacy_restore_keeps_r620_arguments_and_user_parameters(self):
        result, events = self.run_case("restore", parameters="rm_api:client ABI\nexperimental_r620_ada:explicit experiment (bool)\n",
                                       extra=("experimental_r620_ada=1",))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        reload_call = ["reload", "rm_api=620", "gsp_abi=620", "experimental_r620_ada=1"]
        self.assertIn(reload_call, events)
        self.assertLess(next(i for i, row in enumerate(events) if row[0] == "modinfo"), events.index(reload_call))

    def test_restore_retry_preserves_live_core_devices_on_refusal(self):
        module = self.root / "sys/module/nvidia_rs"
        module.mkdir()
        (module / "initstate").write_text("live\n")
        result, events = self.run_case(
            "restore", parameters="experimental_r620_ada:explicit experiment (bool)\n",
            fixture_env={"NV_RESTORE_FIXTURE_RELOAD": "1"})
        self.assertEqual(result.returncode, 1, result.stderr)
        actions = [row for row in events if row[0] in ("sync", "sudo", "reload")]
        self.assertEqual([row[0] for row in actions], ["sync", "sudo", "reload"])
        self.assertEqual(actions[1][:3], ["sudo", "sh", "-c"])
        self.assertIn("drop_caches", actions[1][3])
        self.assertIn("compact_memory", actions[1][3])
        self.assertEqual(actions[2], ["reload", "rm_api=620", "gsp_abi=620"])

    def test_restore_replays_only_after_success_or_safe_failed_settle(self):
        for reload_rc, state, trigger_rc, health_rc in (
            (0, "live", 0, 0), (3, "live", 0, 0), (3, "live", 9, 0),
            (0, "live", 9, 0), (2, "", 0, 0), (1, "live", 0, 0),
            (7, "live", 0, 0), (3, "", 0, 0), (3, "coming", 0, 0),
            (3, "going", 0, 0), (3, "live", 0, 1),
        ):
            with self.subTest(reload=reload_rc, state=state, trigger=trigger_rc, health=health_rc):
                fixture = RestorePreflightTests()
                fixture.setUp()
                try:
                    result, events = fixture.run_case(
                        "restore", parameters="experimental_r620_ada:explicit experiment (bool)\n",
                        fixture_env={"NV_RESTORE_FIXTURE_RELOAD": str(reload_rc),
                                     "NV_RESTORE_FIXTURE_CORE": state,
                                     "NV_RESTORE_FIXTURE_TRIGGER": str(trigger_rc),
                                     "NV_RESTORE_FIXTURE_HEALTH": str(health_rc)})
                    self.assertEqual(result.returncode, reload_rc or trigger_rc, result.stderr)
                    replay = ["sudo", "udevadm", "trigger", "--action=add", "--subsystem-match=misc"]
                    self.assertEqual(replay in events,
                                     reload_rc == 0 or (reload_rc == 3 and state == "live" and health_rc == 0))
                    self.assertEqual(["health", "pre"] in events, reload_rc == 3 and state == "live")
                    self.assertNotIn(["health", "post"], events)
                finally:
                    fixture.doCleanups()

    def test_legacy_swap_preserves_existing_driver_transition_sequence(self):
        result, events = self.run_case("swap", parameters="experimental_r620_ada:explicit experiment (bool)\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(["reload", "--unload-only"], events)
        self.assertTrue(any(row[0] == "sudo" and "insmod" in row for row in events))
        self.assertLess(next(i for i, row in enumerate(events) if row[0] == "modinfo"), events.index(["reload", "--unload-only"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
