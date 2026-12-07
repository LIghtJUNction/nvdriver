#!/usr/bin/env python3
"""Exercise dev_reload.sh alias recovery without modules or device access.

The production shell script runs with its /sys, /proc and /dev paths relocated
into a temporary fixture. Commands that can change host state are replaced by
fixture executables. Set NV_RELOAD_ALIAS_SCRIPT to test another script revision.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SOURCE = Path(os.environ.get(
    "NV_RELOAD_ALIAS_SCRIPT",
    str(Path(__file__).resolve().parents[2] / "tools" / "dev_reload.sh"),
))
BDF = "0000:01:00.0"
ALIASES = ("nvidiactl", "nvidia0", "nvidia1", "nvidia-uvm", "nvidia-modeset")

COMMAND_STUB = r'''
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

root = Path(os.environ["NV_ALIAS_TEST_ROOT"])
config = json.loads((root / "config.json").read_text())
name = Path(sys.argv[0]).name
args = sys.argv[1:]
if name == "command_stub.py":
    name, args = args[0], args[1:]

def record(kind, values):
    line = json.dumps({"command": kind, "args": values}) + "\n"
    fd = os.open(root / "commands.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode())
    finally:
        os.close(fd)

def mounted():
    return set(json.loads((root / "mounted.json").read_text()))

def save_mounted(names):
    (root / "mounted.json").write_text(json.dumps(sorted(names)))

if name == "sudo":
    while args and args[0] in ("-n", "--"):
        args.pop(0)
    sys.exit(subprocess.run(args, check=False).returncode)
elif name == "sleep":
    time.sleep(0.02)
    sys.exit(0)

record(name, args)
if name == "mountpoint":
    alias = Path(args[-1]).name
    if alias == config.get("mountpoint_failure"):
        sys.exit(1)
    sys.exit(0 if alias in mounted() else 32)
elif name == "systemctl":
    service = root / "service-active"
    if args[0] == "is-active":
        sys.exit(0 if service.exists() else 3)
    if args[0] == "stop":
        service.unlink(missing_ok=True)
    elif args[0] == "start":
        service.touch()
elif name == "alias-helper":
    mode = args[0]
    if mode == "--reconcile-caps":
        if args != ["--reconcile-caps"]:
            sys.exit(2)
        if config.get("caps_reconcile_failure"):
            sys.exit(7)
        (root / "caps-reconciled").touch()
        sys.exit(0)
    if mode == "--bind" and config.get("selected_bind_failure"):
        sys.exit(8)
    selected = args[2:] if len(args) > 1 and args[1] == "--only" else config["all_aliases"]
    current = mounted()
    for index, alias in enumerate(selected):
        target = root / "dev" / alias
        if mode == "--unbind":
            if alias in current:
                current.remove(alias)
                if not target.is_symlink() and target.is_file():
                    target.unlink()
            if config.get("partial_unbind_failure") and index == 0:
                save_mounted(current)
                sys.exit(1)
        elif mode == "--bind":
            if target.is_symlink():
                target.unlink()
            target.touch()
            current.add(alias)
        else:
            sys.exit(2)
    save_mounted(current)
elif name == "rmmod":
    module = args[0]
    if config.get("rmmod_failure") == module:
        sys.exit(1)
    shutil.rmtree(root / "sys" / "module" / module, ignore_errors=True)
elif name == "insmod":
    module = Path(args[0]).name.removesuffix(".ko")
    (root / "sys" / "module" / module).mkdir(parents=True, exist_ok=True)
elif name == "tee":
    target = Path(args[-1])
    data = sys.stdin.read()
    target.write_text(data)
    if target.name == "unbind":
        (target.parent / data.strip()).unlink(missing_ok=True)
    sys.stdout.write(data)
elif name in ("udevadm", "journalctl", "health"):
    pass
else:
    raise SystemExit("unexpected fixture command: " + name)
'''


class ReloadAliasSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text()
        cls.shell = shutil.which("sh")
        if cls.shell is None or shutil.which("bash") is None:
            raise unittest.SkipTest("sh and bash are required")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="nvdriver-alias-reload-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for directory in ("bin", "tools", "kernel-open", "dev", "proc", "sys/module"):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        (self.root / "sys/bus/pci/devices" / BDF).mkdir(parents=True)
        driver = self.root / "sys/bus/pci/drivers/nvidia_rs"
        driver.mkdir(parents=True)
        (driver / BDF).symlink_to(self.root / "sys/bus/pci/devices" / BDF)
        (self.root / "sys/module/nvidia_rs").mkdir()
        for name in ("nvidia_rs", "nvidia_rs_modeset", "nvidia_rs_drm"):
            (self.root / "kernel-open" / (name + ".ko")).write_text("fixture module\n")
        (self.root / "service-active").touch()
        (self.root / "sentinel").write_text("unrelated device alias target\n")
        for name in ALIASES:
            (self.root / "dev" / name).symlink_to(self.root / "sentinel")
        stub = self.root / "command_stub.py"
        stub.write_text("#!" + sys.executable + "\n" + COMMAND_STUB)
        stub.chmod(0o700)
        for name in ("sudo", "systemctl", "mountpoint", "rmmod", "insmod", "tee", "sleep", "udevadm", "journalctl"):
            (self.root / "bin" / name).symlink_to(stub)
        for name, command in (("bind_dev_nodes.sh", "alias-helper"), ("dev_health.sh", "health")):
            script = self.root / "tools" / name
            script.write_text('#!/bin/sh\nexec "$NV_ALIAS_TEST_PYTHON" "$NV_ALIAS_TEST_ROOT/command_stub.py" ' + command + ' "$@"\n')
            script.chmod(0o700)
        source = self.source
        for name in ("sys", "proc", "dev"):
            source = source.replace("/" + name + "/", str(self.root / name) + "/")
        self.script = self.root / "tools/dev_reload.sh"
        self.script.write_text(source)
        self.config = {"all_aliases": list(ALIASES)}
        self.wanted = set()
        self.result = None

    def fixture(self, wanted, *, modules=(), **config):
        self.wanted = set(wanted)
        for name in self.wanted:
            path = self.root / "dev" / name
            path.unlink()
            path.touch()
        for module in modules:
            (self.root / "sys/module" / module).mkdir(parents=True, exist_ok=True)
        self.config.update(config)
        (self.root / "config.json").write_text(json.dumps(self.config))
        (self.root / "mounted.json").write_text(json.dumps(sorted(self.wanted)))

    def run_reload(self, *arguments):
        env = dict(os.environ)
        env.pop("BASH_ENV", None)
        env.pop("ENV", None)
        env.update({
            "PATH": str(self.root / "bin") + os.pathsep + env.get("PATH", "/usr/bin:/bin"),
            "NV_ALIAS_TEST_ROOT": str(self.root),
            "NV_ALIAS_TEST_PYTHON": sys.executable,
            "NV_RS_DEV_RELOAD_BDF": BDF,
        })
        self.result = subprocess.run(
            [self.shell, str(self.script), *arguments], cwd=self.root, env=env,
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
        )
        log = self.root / "commands.jsonl"
        self.events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return self.result

    def calls(self, command):
        return [event["args"] for event in self.events if event["command"] == command]

    def assert_snapshot_restored(self):
        current = set(json.loads((self.root / "mounted.json").read_text()))
        self.assertEqual(current, self.wanted, self.result)
        for alias in set(ALIASES) - self.wanted:
            path = self.root / "dev" / alias
            self.assertTrue(path.is_symlink(), (alias, self.result))
            self.assertEqual(path.readlink(), self.root / "sentinel")

    def assert_helper_selection(self, modes):
        calls = [call for call in self.calls("alias-helper") if call[0] in ("--bind", "--unbind")]
        self.assertEqual([call[0] for call in calls], modes, self.result)
        for call in calls:
            self.assertEqual(call[1], "--only", call)
            self.assertEqual(set(call[2:]), self.wanted, call)
            self.assertEqual(len(call[2:]), len(self.wanted), call)

    def test_gpu_only_snapshot_and_module_arguments(self):
        self.fixture({"nvidia1"})
        result = self.run_reload("debug_name=two words", "dyndbg=+p")
        self.assertEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        for call in self.calls("mountpoint"):
            self.assertEqual(call[:3], ["--nofollow", "-q", "--"], call)
        self.assertEqual(self.calls("insmod"), [[
            "kernel-open/nvidia_rs.ko", "pci_target=" + BDF,
            "runtime_engines=1", "debug_name=two words", "dyndbg=+p",
        ]])

    def test_uvm_only_snapshot(self):
        self.fixture({"nvidia-uvm"})
        result = self.run_reload("kernel-open/nvidia_rs.ko", "runtime_engines=0")
        self.assertEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assertEqual(self.calls("insmod")[0][-1], "runtime_engines=0")

    def test_empty_snapshot_does_not_touch_aliases(self):
        self.fixture(set())
        result = self.run_reload()
        self.assertEqual(result.returncode, 0, result)
        self.assert_helper_selection([])
        self.assertEqual(self.calls("alias-helper"), [["--reconcile-caps"]])
        self.assertTrue((self.root / "caps-reconciled").exists())
        self.assert_snapshot_restored()

    def test_capability_failure_prevents_success_and_alias_restore(self):
        self.fixture({"nvidia1"}, caps_reconcile_failure=True)
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind"])
        self.assertIn(["--reconcile-caps"], self.calls("alias-helper"))
        self.assertNotIn(["post"], self.calls("health"))

    def test_selected_bind_failure_prevents_success(self):
        self.fixture({"nvidia-uvm"}, selected_bind_failure=True)
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assertTrue((self.root / "caps-reconciled").exists())
        self.assertNotIn(["post"], self.calls("health"))

    def test_mountpoint_error_precedes_service_stop(self):
        self.fixture({"nvidia1"}, mountpoint_failure="nvidiactl")
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertFalse(any(call[0] == "stop" for call in self.calls("systemctl")), self.events)
        self.assertFalse(self.calls("alias-helper"), self.events)
        self.assertFalse(self.calls("rmmod") + self.calls("insmod"), self.events)
        self.assertTrue((self.root / "service-active").exists())
        self.assert_snapshot_restored()

    def test_partial_unbind_failure_restores_snapshot_and_service(self):
        self.fixture({"nvidia1", "nvidia-uvm"}, partial_unbind_failure=True)
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assertFalse(self.calls("rmmod") + self.calls("insmod"), self.events)
        self.assertTrue((self.root / "service-active").exists())
        self.assertTrue(any(call[0] == "start" for call in self.calls("systemctl")))

    def test_drm_unload_failure_restores_exact_snapshot(self):
        self.fixture({"nvidia1"}, modules=("nvidia_rs_drm",), rmmod_failure="nvidia_rs_drm")
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assertEqual(self.calls("rmmod"), [["nvidia_rs_drm"]])
        self.assertTrue((self.root / "service-active").exists())

    def test_modeset_unload_failure_restores_exact_snapshot(self):
        self.fixture({"nvidia-uvm"}, modules=("nvidia_rs_drm", "nvidia_rs_modeset"), rmmod_failure="nvidia_rs_modeset")
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assertEqual(self.calls("rmmod"), [["nvidia_rs_drm"], ["nvidia_rs_modeset"]])
        self.assertEqual(self.calls("insmod"), [["kernel-open/nvidia_rs_drm.ko"]])
        self.assertTrue((self.root / "service-active").exists())


if __name__ == "__main__":
    unittest.main()
