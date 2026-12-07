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
import signal
import subprocess
import sys
import tempfile
import time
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
import re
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

def save_generation(alias, generation=None):
    state = root / "mounted-generations.json"
    values = json.loads(state.read_text()) if state.exists() else {}
    if generation is None:
        values.pop(alias, None)
    else:
        values[alias] = generation
    state.write_text(json.dumps(values))

def capability_owner(minor, target):
    # Model a non-default device owner without requiring chown or privileges.
    state = root / "caps-owners.json"
    owners = json.loads(state.read_text()) if state.exists() else {}
    metadata = target.stat()
    return owners.get(str(minor), [metadata.st_uid, metadata.st_gid])

def save_capability_owner(minor, owner=None):
    state = root / "caps-owners.json"
    owners = json.loads(state.read_text()) if state.exists() else {}
    if owner is None:
        owners.pop(str(minor), None)
    else:
        owners[str(minor)] = owner
    state.write_text(json.dumps(owners))

if name == "sudo":
    while args and args[0] in ("-n", "--"):
        args.pop(0)
    sys.exit(subprocess.run(args, check=False).returncode)
elif name == "sleep":
    time.sleep(0 if config.get("fast_poll") else 0.02)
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
        counter = root / "service-stop-count"
        count = int(counter.read_text()) + 1 if counter.exists() else 1
        counter.write_text(str(count))
        if count == config.get("service_stop_failure_at"):
            sys.exit(5)
        service.unlink(missing_ok=True)
    elif args[0] == "start":
        if not config.get("service_start_inactive"):
            service.touch()
elif name == "ls":
    if args[:1] == ["-l"] and Path(args[-1]).name == "fd":
        if config.get("holder_before_display") or (
                config.get("holder_after_display") and (root / "display-removed").exists()):
            print(f"fixture descriptor -> {root}/dev/nvidia0")
elif name == "alias-helper":
    mode = args[0]
    if mode in ("--unbind-caps", "--reconcile-caps", "--restore-caps"):
        receipts = []
        if mode in ("--restore-caps", "--reconcile-caps"):
            if mode == "--restore-caps" and len(args) < 2:
                sys.exit(2)
            for token in args[1:]:
                parts = token.split(":")
                if (len(parts) != 6 or parts[0] not in {"1", "2", "4323"}
                        or re.fullmatch(r"[0-7]{4}", parts[1]) is None
                        or any(re.fullmatch(r"0|[1-9][0-9]*", part) is None for part in parts[2:])):
                    sys.exit(2)
                receipts.append(parts)
            if len({parts[0] for parts in receipts}) != len(receipts):
                sys.exit(2)
            if len({tuple(parts[4:]) for parts in receipts}) > 1:
                sys.exit(2)
        elif args != [mode]:
            sys.exit(2)
        registration = root / "caps-major"
        major = registration.read_text().strip() if registration.exists() else None
        caps = root / "dev/nvidia-caps"
        if receipts:
            directory = caps.stat()
            if caps.is_symlink() or any(
                    (int(parts[4]), int(parts[5])) != (directory.st_dev, directory.st_ino)
                    for parts in receipts):
                sys.exit(7)
        if mode == "--unbind-caps":
            # Refuse any unproven canonical device before removing an owned one.
            for minor in (1, 2, 4323):
                target = caps / f"nvidia-cap{minor}"
                if not target.exists() and not target.is_symlink():
                    continue
                if (major is None or target.is_symlink() or not target.is_file()
                        or target.read_text() != f"{major}:{minor}\n"):
                    sys.exit(7)
            for minor in (1, 2, 4323):
                target = caps / f"nvidia-cap{minor}"
                if (major is not None and not target.is_symlink() and target.is_file()
                        and target.read_text() == f"{major}:{minor}\n"):
                    metadata = target.stat()
                    uid, gid = capability_owner(minor, target)
                    directory = target.parent.stat()
                    receipt = (f"{minor}:{metadata.st_mode & 0o7777:04o}:"
                               f"{uid}:{gid}:{directory.st_dev}:{directory.st_ino}")
                    target.unlink()
                    save_capability_owner(minor)
                    print(receipt, flush=True)
                    if (config.get("caps_unbind_failure")
                            or minor == config.get("caps_unbind_failure_after")):
                        if config.get("replace_caps_directory"):
                            target.parent.rename(root / "previous-caps")
                            target.parent.mkdir()
                            (target.parent / "replacement-owner").write_text("untouched replacement\n")
                        sys.exit(7)
        elif mode == "--restore-caps":
            if major is None:
                sys.exit(7)
            failed = False
            for minor, mode_bits, uid, gid, _, _ in receipts:
                target = root / "dev/nvidia-caps" / f"nvidia-cap{minor}"
                expected = f"{major}:{minor}\n"
                allowed_mode = int(mode_bits, 8) & (0o444 if minor == "2" else 0o400)
                if target.exists() or target.is_symlink():
                    metadata = target.stat()
                    if (not target.is_file() or target.read_text() != expected
                            or metadata.st_mode & 0o7777 & ~allowed_mode
                            or capability_owner(minor, target) != [int(uid), int(gid)]):
                        failed = True
                else:
                    target.write_text(expected)
                    target.chmod(allowed_mode)
                    save_capability_owner(minor, [int(uid), int(gid)])
            sys.exit(7 if failed else 0)
        else:
            if config.get("caps_reconcile_failure"):
                sys.exit(7)
            if receipts and major is None:
                sys.exit(7)
            if major is not None:
                receipt_map = {int(parts[0]): parts for parts in receipts}
                for minor in (1, 2, 4323):
                    target = root / "dev/nvidia-caps" / f"nvidia-cap{minor}"
                    expected = f"{major}:{minor}\n"
                    policy = 0o444 if minor == 2 else 0o400
                    receipt = receipt_map.get(minor)
                    allowed_mode = int(receipt[1], 8) & policy if receipt else policy
                    owner = [int(receipt[2]), int(receipt[3])] if receipt else [os.getuid(), os.getgid()]
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    target.write_text(expected)
                    target.chmod(allowed_mode)
                    save_capability_owner(minor, owner)
            (root / "caps-reconciled").touch()
        sys.exit(0)
    selected = args[2:] if len(args) > 1 and args[1] == "--only" else config["all_aliases"]
    if mode == "--bind":
        missing = set(config.get("missing_aliases", []))
        if not (root / "sys/module/nvidia_rs_modeset").exists():
            missing.add("nvidia-modeset")
        # Model the helper's strict all-requested-sources preflight. Reload must
        # invoke it separately for healthy aliases to recover after one fails.
        if config.get("selected_bind_failure") or missing.intersection(selected):
            sys.exit(8)
    current = mounted()
    for index, alias in enumerate(selected):
        target = root / "dev" / alias
        if mode == "--unbind":
            if alias in current:
                current.remove(alias)
                save_generation(alias)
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
            if alias == "nvidia-modeset":
                save_generation(alias, int((root / "modeset-generation").read_text()))
        else:
            sys.exit(2)
    save_mounted(current)
elif name == "rmmod":
    module = args[0]
    delayed = config.get("delayed_rmmod") == module
    if delayed:
        (root / "delayed-rmmod-ready").write_text(str(os.getpid()))
        (root / "delayed-rmmod-service").write_text(
            "active" if (root / "service-active").exists() else "inactive")
        while not (root / "release-rmmod").exists():
            time.sleep(0.01)
    if config.get("rmmod_failure") == module:
        sys.exit(1)
    shutil.rmtree(root / "sys" / "module" / module, ignore_errors=True)
    if module == "nvidia_rs":
        (root / "caps-major").unlink(missing_ok=True)
    else:
        (root / "display-removed").touch()
    if delayed:
        (root / "delayed-rmmod-done").touch()
elif name == "insmod":
    module = Path(args[0]).name.removesuffix(".ko")
    if config.get("insmod_failure") == module:
        sys.exit(9)
    (root / "sys" / "module" / module).mkdir(parents=True, exist_ok=True)
    if module == "nvidia_rs":
        (root / "caps-major").write_text("241\n")
        if config.get("replace_caps_directory_on_load"):
            caps = root / "dev/nvidia-caps"
            caps.rename(root / "previous-caps")
            caps.mkdir()
            (caps / "replacement-owner").write_text("untouched replacement\n")
    elif module == "nvidia_rs_modeset":
        generation = root / "modeset-generation"
        generation.write_text(str(int(generation.read_text()) + 1))
elif name == "tee":
    target = Path(args[-1])
    data = sys.stdin.read()
    target.write_text(data)
    if target.name == "unbind":
        if config.get("pci_unbind_failure"):
            sys.exit(6)
        if not config.get("pci_unbind_still_bound"):
            (target.parent / data.strip()).unlink(missing_ok=True)
    sys.stdout.write(data)
elif name == "udevadm":
    if config.get("udev_failure"):
        sys.exit(6)
elif name in ("journalctl", "health"):
    pass
else:
    raise SystemExit("unexpected fixture command: " + name)
'''


class ReloadAliasSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text()
        if any("python3 tools/dev_reload_state.py" in line
               for line in cls.source.splitlines()
               if not line.lstrip().startswith("#")):
            raise unittest.SkipTest(
                "Journal-based reload is covered by tools/test_dev_reload_gate.py; "
                "set NV_RELOAD_ALIAS_SCRIPT to exercise a standalone revision.")
        cls.shell = shutil.which("sh")
        if cls.shell is None or shutil.which("bash") is None:
            raise unittest.SkipTest("sh and bash are required")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="nvdriver-alias-reload-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for directory in ("bin", "tools", "kernel-open", "dev", "proc", "sys/module"):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        (self.root / "proc/123/fd").mkdir(parents=True)
        (self.root / "proc/123/comm").write_text("fixture-client\n")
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
        caps = self.root / "dev/nvidia-caps"
        caps.mkdir()
        (self.root / "caps-major").write_text("240\n")
        (self.root / "modeset-generation").write_text("0")
        for minor in (1, 2, 4323):
            (caps / f"nvidia-cap{minor}").write_text(f"240:{minor}\n")
        stub = self.root / "command_stub.py"
        stub.write_text("#!" + sys.executable + "\n" + COMMAND_STUB)
        stub.chmod(0o700)
        for name in ("sudo", "systemctl", "mountpoint", "rmmod", "insmod", "tee", "sleep", "udevadm", "journalctl", "ls"):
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
        if "nvidia_rs_modeset" in modules:
            (self.root / "modeset-generation").write_text("1")
        generations = {"nvidia-modeset": 1} if "nvidia-modeset" in self.wanted else {}
        (self.root / "mounted-generations.json").write_text(json.dumps(generations))
        self.config.update(config)
        (self.root / "config.json").write_text(json.dumps(self.config))
        (self.root / "mounted.json").write_text(json.dumps(sorted(self.wanted)))

    def environment(self):
        env = dict(os.environ)
        env.pop("BASH_ENV", None)
        env.pop("ENV", None)
        env.update({
            "PATH": str(self.root / "bin") + os.pathsep + env.get("PATH", "/usr/bin:/bin"),
            "NV_ALIAS_TEST_ROOT": str(self.root),
            "NV_ALIAS_TEST_PYTHON": sys.executable,
            "NV_RS_DEV_RELOAD_BDF": BDF,
        })
        return env

    def read_events(self):
        log = self.root / "commands.jsonl"
        self.events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def run_reload(self, *arguments):
        self.result = subprocess.run(
            [self.shell, str(self.script), *arguments], cwd=self.root, env=self.environment(),
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
        )
        self.read_events()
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
        index = 0
        for mode in modes:
            if mode == "--bind":
                batch = calls[index:index + len(self.wanted)]
                self.assertEqual(len(batch), len(self.wanted), calls)
                for call in batch:
                    self.assertEqual(call[:2], [mode, "--only"], call)
                    self.assertEqual(len(call), 3, call)
                self.assertEqual({call[2] for call in batch}, self.wanted, batch)
                index += len(self.wanted)
            else:
                self.assertLess(index, len(calls), calls)
                call = calls[index]
                self.assertEqual(call[:2], [mode, "--only"], call)
                self.assertEqual(set(call[2:]), self.wanted, call)
                self.assertEqual(len(call[2:]), len(self.wanted), call)
                index += 1
        self.assertEqual(index, len(calls), calls)

    def assert_caps(self, major):
        for minor in (1, 2, 4323):
            target = self.root / "dev/nvidia-caps" / f"nvidia-cap{minor}"
            if major is None:
                self.assertFalse(target.exists(), target)
            else:
                self.assertEqual(target.read_text(), f"{major}:{minor}\n")

    def caps_calls(self, mode):
        return [call for call in self.calls("alias-helper") if call[0] == mode]

    def assert_restore_receipts(self, minors, mode="--restore-caps"):
        calls = self.caps_calls(mode)
        self.assertEqual(len(calls), 1, calls)
        receipts = [token.split(":") for token in calls[0][1:]]
        self.assertTrue(all(len(parts) == 6 for parts in receipts), receipts)
        self.assertEqual([parts[0] for parts in receipts], minors)
        return receipts

    def restrict_capability(self):
        node = self.root / "dev/nvidia-caps/nvidia-cap2"
        node.chmod(0o400)
        # Virtual ownership lets this integration fixture distinguish receipt
        # restoration from default-owner creation without privileged chown.
        (self.root / "caps-owners.json").write_text(json.dumps({"2": [9123, 9124]}))
        directory = node.parent.stat()
        self.restricted_receipt = ["2", "0400", "9123", "9124",
                                   str(directory.st_dev), str(directory.st_ino)]

    def assert_restricted_capability(self, major):
        node = self.root / "dev/nvidia-caps/nvidia-cap2"
        self.assertEqual(node.read_text(), f"{major}:2\n")
        self.assertEqual(node.stat().st_mode & 0o7777, 0o400)
        self.assertEqual(json.loads((self.root / "caps-owners.json").read_text())["2"], [9123, 9124])
        receipts = self.assert_restore_receipts(["1", "2", "4323"], "--reconcile-caps")
        self.assertEqual(receipts[1], self.restricted_receipt)

    def assert_caps_removed_before_core_teardown(self):
        cleanup_event = {"command": "alias-helper", "args": ["--unbind-caps"]}
        self.assertIn(cleanup_event, self.events)
        cleanup = self.events.index(cleanup_event)
        teardown = [index for index, event in enumerate(self.events)
                    if event == {"command": "rmmod", "args": ["nvidia_rs"]}]
        self.assertTrue(teardown, self.events)
        self.assertLess(cleanup, min(teardown), self.events)

    def node_identity(self):
        paths = [self.root / "dev" / name for name in ALIASES]
        paths.extend(self.root / "dev/nvidia-caps" / f"nvidia-cap{minor}" for minor in (1, 2, 4323))
        return {
            str(path): None if not path.exists() and not path.is_symlink() else (
                path.lstat().st_ino, path.lstat().st_mode,
                str(path.readlink()) if path.is_symlink() else path.read_bytes(),
            ) for path in paths
        }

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
        self.assertEqual(sum(call[0] == "stop" for call in self.calls("systemctl")), 1)

    def test_uvm_only_snapshot(self):
        self.fixture({"nvidia-uvm"})
        result = self.run_reload("kernel-open/nvidia_rs.ko", "runtime_engines=0")
        self.assertEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assertEqual(self.calls("insmod")[0][-1], "runtime_engines=0")

    def test_empty_snapshot_does_not_touch_aliases(self):
        self.fixture(set())
        self.restrict_capability()
        result = self.run_reload()
        self.assertEqual(result.returncode, 0, result)
        self.assert_helper_selection([])
        self.assertEqual([call[0] for call in self.calls("alias-helper")], ["--unbind-caps", "--reconcile-caps"])
        self.assertTrue((self.root / "caps-reconciled").exists())
        self.assert_caps(241)
        self.assert_restricted_capability(241)
        self.assert_caps_removed_before_core_teardown()
        self.assert_snapshot_restored()

    def test_no_capability_receipts_use_new_driver_defaults(self):
        self.fixture(set())
        for minor in (1, 2, 4323):
            (self.root / "dev/nvidia-caps" / f"nvidia-cap{minor}").unlink()
        result = self.run_reload()
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(self.calls("alias-helper"), [["--unbind-caps"], ["--reconcile-caps"]])
        self.assert_caps(241)
        for minor, mode in ((1, 0o400), (2, 0o444), (4323, 0o400)):
            self.assertEqual((self.root / "dev/nvidia-caps" / f"nvidia-cap{minor}").stat().st_mode & 0o7777, mode)
        self.assert_snapshot_restored()

    def test_new_major_refuses_receipts_for_a_replaced_capability_directory(self):
        self.fixture({"nvidiactl", "nvidia1"}, replace_caps_directory_on_load=True)
        self.restrict_capability()
        caps = self.root / "dev/nvidia-caps"
        original = caps.stat()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual((self.root / "caps-major").read_text(), "241\n")
        receipts = self.assert_restore_receipts(["1", "2", "4323"], "--reconcile-caps")
        self.assertEqual(receipts[1], self.restricted_receipt)
        self.assertNotEqual(caps.stat().st_ino, original.st_ino)
        self.assertEqual({path.name for path in caps.iterdir()}, {"replacement-owner"})
        self.assertEqual((caps / "replacement-owner").read_text(), "untouched replacement\n")
        self.assertFalse((self.root / "caps-reconciled").exists())
        self.assert_snapshot_restored()
        self.assertNotIn(["post"], self.calls("health"))

    def test_capability_failure_still_restores_all_standard_aliases(self):
        self.fixture({"nvidiactl", "nvidia1", "nvidia-uvm"}, caps_reconcile_failure=True)
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assert_restore_receipts(["1", "2", "4323"], "--reconcile-caps")
        self.assertNotIn(["post"], self.calls("health"))
        self.assert_caps(None)

    def test_missing_uvm_still_restores_control_and_gpu(self):
        self.fixture({"nvidiactl", "nvidia0", "nvidia-uvm"}, missing_aliases=["nvidia-uvm"])
        self.restrict_capability()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assertEqual(set(json.loads((self.root / "mounted.json").read_text())), {"nvidiactl", "nvidia0"})
        self.assertFalse((self.root / "dev/nvidia-uvm").exists())
        self.assert_caps(241)
        self.assert_restricted_capability(241)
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
        self.assert_caps(240)
        self.assertFalse(self.caps_calls("--reconcile-caps"))

    def test_alias_failure_preserves_untouched_capability_layout(self):
        self.fixture({"nvidia1", "nvidia-uvm"}, partial_unbind_failure=True)
        caps = self.root / "dev/nvidia-caps"
        (caps / "nvidia-cap1").unlink()
        (caps / "nvidia-cap1").symlink_to(self.root / "sentinel")
        (caps / "nvidia-cap2").unlink()
        (caps / "nvidia-cap4323").write_text("unrelated capability owner\n")
        original = {path: value for path, value in self.node_identity().items() if "/nvidia-caps/" in path}
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_snapshot_restored()
        self.assertEqual(original, {path: value for path, value in self.node_identity().items() if "/nvidia-caps/" in path})
        self.assertEqual((self.root / "sentinel").read_text(), "unrelated device alias target\n")
        self.assertFalse(any(call[0].endswith("caps") for call in self.calls("alias-helper")))

    def test_partial_caps_cleanup_failure_restores_nodes_without_teardown(self):
        self.fixture({"nvidiactl", "nvidia1"}, caps_unbind_failure=True)
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assert_caps(240)
        self.assertFalse(self.calls("rmmod") + self.calls("insmod"), self.events)
        self.assertTrue((self.root / "service-active").exists())
        self.assert_restore_receipts(["1"])
        self.assertFalse(self.caps_calls("--reconcile-caps"))

    def test_foreign_capability_preflight_refuses_before_any_deletion(self):
        self.fixture({"nvidiactl", "nvidia1"})
        caps = self.root / "dev/nvidia-caps"
        foreign = caps / "nvidia-cap1"
        foreign.write_text("239:1\n")
        original = foreign.lstat().st_ino, foreign.read_bytes()
        owned = caps / "nvidia-cap2"
        owned_identity = owned.lstat().st_ino, owned.read_bytes()
        (caps / "nvidia-cap4323").unlink()
        result = self.run_reload()
        self.assertEqual(result.returncode, 7, result)
        self.assert_snapshot_restored()
        self.assertEqual((foreign.lstat().st_ino, foreign.read_bytes()), original)
        self.assertEqual((owned.lstat().st_ino, owned.read_bytes()), owned_identity)
        self.assertEqual((caps / "nvidia-cap2").read_text(), "240:2\n")
        self.assertFalse((caps / "nvidia-cap4323").exists())
        self.assertFalse(self.caps_calls("--restore-caps"))
        self.assertFalse(self.caps_calls("--reconcile-caps"))
        self.assertFalse(self.calls("rmmod") + self.calls("insmod"), self.events)
        self.assertTrue((self.root / "service-active").exists())

    def test_partial_caps_rollback_preserves_local_access_restrictions(self):
        self.fixture({"nvidiactl"}, caps_unbind_failure_after=2)
        node = self.root / "dev/nvidia-caps/nvidia-cap2"
        node.chmod(0o400)
        (node.parent / "nvidia-cap4323").unlink()
        original = node.stat()
        directory = node.parent.stat()
        result = self.run_reload()
        self.assertEqual(result.returncode, 7, result)
        receipt = self.assert_restore_receipts(["1", "2"])[1]
        self.assertEqual(receipt, ["2", "0400", str(original.st_uid), str(original.st_gid),
                                   str(directory.st_dev), str(directory.st_ino)])
        restored = node.stat()
        self.assertEqual((restored.st_mode & 0o7777, restored.st_uid, restored.st_gid),
                         (0o400, original.st_uid, original.st_gid))
        self.assertFalse((node.parent / "nvidia-cap4323").exists())
        self.assert_snapshot_restored()

    def test_caps_rollback_refuses_a_replacement_directory(self):
        self.fixture({"nvidiactl"}, caps_unbind_failure=True, replace_caps_directory=True)
        caps = self.root / "dev/nvidia-caps"
        original_directory = caps.stat()
        result = self.run_reload()
        self.assertEqual(result.returncode, 7, result)
        receipt = self.assert_restore_receipts(["1"])[0]
        self.assertEqual(receipt[-2:], [str(original_directory.st_dev), str(original_directory.st_ino)])
        self.assertNotEqual(caps.stat().st_ino, original_directory.st_ino)
        self.assertEqual({path.name for path in caps.iterdir()}, {"replacement-owner"})
        self.assertEqual((caps / "replacement-owner").read_text(), "untouched replacement\n")
        self.assert_snapshot_restored()

    def test_completed_pci_unbind_failure_restores_display_nodes_and_persistence(self):
        self.fixture({"nvidiactl", "nvidia1", "nvidia-modeset"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"),
                     pci_unbind_failure=True)
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(self.calls("rmmod"), [["nvidia_rs_drm"], ["nvidia_rs_modeset"]])
        self.assertEqual(self.calls("insmod"), [["kernel-open/nvidia_rs_modeset.ko"],
                                               ["kernel-open/nvidia_rs_drm.ko"]])
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assert_caps(240)
        self.assert_restore_receipts(["1", "2", "4323"])
        self.assertFalse(self.caps_calls("--reconcile-caps"))
        self.assertTrue((self.root / "service-active").exists())
        generation = int((self.root / "modeset-generation").read_text())
        self.assertEqual(generation, 2)
        self.assertEqual(json.loads((self.root / "mounted-generations.json").read_text())["nvidia-modeset"], generation)
        restored = max(i for i, event in enumerate(self.events)
                       if event["command"] == "alias-helper")
        restarted = max(i for i, event in enumerate(self.events)
                        if event["command"] == "systemctl" and event["args"][0] == "start")
        self.assertLess(restored, restarted)
        self.assertTrue((self.root / "sys/bus/pci/drivers/nvidia_rs" / BDF).exists())
        self.assertNotIn(["post"], self.calls("health"))

    def test_completed_unbind_recovery_continues_after_display_and_alias_failures(self):
        self.fixture({"nvidiactl", "nvidia1", "nvidia-uvm", "nvidia-modeset"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"),
                     pci_unbind_failure=True, insmod_failure="nvidia_rs_modeset",
                     missing_aliases=["nvidia-uvm"])
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(self.calls("insmod"), [["kernel-open/nvidia_rs_modeset.ko"]])
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assertEqual(set(json.loads((self.root / "mounted.json").read_text())), {"nvidiactl", "nvidia1"})
        self.assert_caps(240)
        self.assert_restore_receipts(["1", "2", "4323"])
        self.assertTrue((self.root / "service-active").exists())
        self.assertIn("failed to restore display modules", result.stderr)
        self.assertIn("failed to restore all original device nodes", result.stderr)
        self.assertNotIn(["nvidia_rs"], self.calls("rmmod"))

    def test_successful_unbind_command_that_stays_bound_restores_inactive_service_state(self):
        self.fixture({"nvidiactl", "nvidia-modeset"}, modules=("nvidia_rs_modeset",),
                     pci_unbind_still_bound=True)
        (self.root / "service-active").unlink()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(self.calls("rmmod"), [["nvidia_rs_modeset"]])
        self.assertEqual(self.calls("insmod"), [["kernel-open/nvidia_rs_modeset.ko"]])
        self.assert_snapshot_restored()
        self.assert_caps(240)
        self.assertFalse((self.root / "service-active").exists())
        self.assertFalse(any(call[0] == "start" for call in self.calls("systemctl")))

    def test_drm_unload_failure_restores_exact_snapshot(self):
        self.fixture({"nvidia1"}, modules=("nvidia_rs_drm",), rmmod_failure="nvidia_rs_drm")
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--bind"])
        self.assert_snapshot_restored()
        self.assertEqual(self.calls("rmmod"), [["nvidia_rs_drm"]])
        self.assertTrue((self.root / "service-active").exists())
        self.assertFalse(any(call[0].endswith("caps") for call in self.calls("alias-helper")))
        self.assert_caps(240)

    def test_modeset_unload_failure_restores_exact_snapshot(self):
        self.fixture({"nvidia-uvm"}, modules=("nvidia_rs_drm", "nvidia_rs_modeset"), rmmod_failure="nvidia_rs_modeset")
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--bind"])
        self.assert_snapshot_restored()
        self.assertEqual(self.calls("rmmod"), [["nvidia_rs_drm"], ["nvidia_rs_modeset"]])
        self.assertEqual(self.calls("insmod"), [["kernel-open/nvidia_rs_drm.ko"]])
        self.assertTrue((self.root / "service-active").exists())
        self.assertFalse(any(call[0].endswith("caps") for call in self.calls("alias-helper")))
        self.assert_caps(240)

    def test_failed_replacement_has_no_stale_capability_nodes(self):
        self.fixture({"nvidiactl", "nvidia0"}, insmod_failure="nvidia_rs")
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind"])
        self.assert_caps_removed_before_core_teardown()
        self.assert_caps(None)
        self.assertFalse((self.root / "caps-major").exists())
        self.assertFalse(self.caps_calls("--reconcile-caps"))
        self.assertNotIn(["post"], self.calls("health"))

    def test_failed_core_unload_recreates_caps_for_the_loaded_driver(self):
        self.fixture({"nvidiactl"}, rmmod_failure="nvidia_rs")
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assert_caps_removed_before_core_teardown()
        self.assert_caps(240)
        self.assertFalse(self.calls("insmod"))

    def test_partial_display_load_failure_restores_healthy_core_aliases(self):
        self.fixture({"nvidiactl", "nvidia0", "nvidia-uvm", "nvidia-modeset"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"),
                     insmod_failure="nvidia_rs_modeset")
        self.restrict_capability()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assertEqual(set(json.loads((self.root / "mounted.json").read_text())),
                         {"nvidiactl", "nvidia0", "nvidia-uvm"})
        self.assertNotIn(["kernel-open/nvidia_rs_drm.ko"], self.calls("insmod"))
        self.assert_caps(241)
        self.assert_restricted_capability(241)
        self.assertNotIn(["post"], self.calls("health"))

    def test_drm_load_failure_restores_available_aliases_and_caps(self):
        self.fixture({"nvidiactl", "nvidia0", "nvidia-modeset"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"),
                     insmod_failure="nvidia_rs_drm")
        self.restrict_capability()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assert_caps(241)
        self.assert_restricted_capability(241)
        self.assertNotIn(["post"], self.calls("health"))

    def test_udev_failure_still_restores_available_aliases_and_caps(self):
        self.fixture({"nvidiactl", "nvidia1", "nvidia-uvm"}, udev_failure=True)
        self.restrict_capability()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assert_caps(241)
        self.assert_restricted_capability(241)
        self.assertNotIn(["post"], self.calls("health"))

    def test_initial_holder_prevents_display_removal(self):
        self.fixture({"nvidiactl", "nvidia1"}, modules=("nvidia_rs_drm", "nvidia_rs_modeset"),
                     holder_before_display=True)
        original = self.node_identity()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(self.node_identity(), original)
        self.assertFalse(self.calls("rmmod") + self.calls("insmod") + self.calls("alias-helper"))
        self.assertTrue((self.root / "service-active").exists())

    def test_display_removal_requires_restored_active_persistence(self):
        self.fixture({"nvidiactl", "nvidia1"}, modules=("nvidia_rs_drm",),
                     service_start_inactive=True)
        original = self.node_identity()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertIn("failed to restore the active persistence service", result.stderr)
        self.assertEqual(self.node_identity(), original)
        self.assertFalse(self.calls("rmmod") + self.calls("insmod") + self.calls("alias-helper"))

    def assert_post_display_refusal_restores_state(self, **config):
        self.fixture({"nvidiactl", "nvidia-modeset", "nvidia1"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"), **config)
        original = self.node_identity()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(self.node_identity(), original)
        self.assertEqual(self.calls("rmmod"), [["nvidia_rs_drm"], ["nvidia_rs_modeset"]])
        self.assertEqual(self.calls("insmod"), [["kernel-open/nvidia_rs_modeset.ko"],
                                               ["kernel-open/nvidia_rs_drm.ko"]])
        generation = int((self.root / "modeset-generation").read_text())
        self.assertEqual(generation, 2)
        self.assertEqual(json.loads((self.root / "mounted-generations.json").read_text())["nvidia-modeset"], generation)
        self.assert_helper_selection(["--bind"])
        self.assertFalse(any(call[0].endswith("caps") for call in self.calls("alias-helper")))
        self.assertTrue((self.root / "service-active").exists())

    def test_post_display_holder_rebinds_reloaded_modeset_without_touching_caps(self):
        self.assert_post_display_refusal_restores_state(holder_after_display=True)

    def test_second_service_stop_failure_rebinds_reloaded_modeset_without_touching_caps(self):
        self.assert_post_display_refusal_restores_state(service_stop_failure_at=2)

    def exercise_display_timeout(self, module):
        self.fixture({"nvidiactl", "nvidia1", "nvidia-uvm", "nvidia-modeset"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"),
                     delayed_rmmod=module, fast_poll=True)
        original = self.node_identity()
        stdout = self.root / "reload.stdout"
        stderr = self.root / "reload.stderr"
        arguments = [self.shell, str(self.script)]
        # File-backed output lets the parent exit while its deliberately blocked
        # child still holds stdout. A private process group bounds all cleanup.
        with stdout.open("w") as output, stderr.open("w") as errors:
            process = subprocess.Popen(arguments, cwd=self.root, env=self.environment(),
                                       stdout=output, stderr=errors, start_new_session=True)
            try:
                status = process.wait(timeout=10)
                self.result = subprocess.CompletedProcess(arguments, status, stdout.read_text(), stderr.read_text())
                self.read_events()
                self.assertNotEqual(status, 0, self.result)
                self.assertIn("has not returned after 60 s", self.result.stdout)
                worker = int((self.root / "delayed-rmmod-ready").read_text())
                os.kill(worker, 0)  # The timeout really precedes the child's return.
                self.assertFalse((self.root / "delayed-rmmod-done").exists())
                self.assertEqual((self.root / "delayed-rmmod-service").read_text(), "active")
                self.assertTrue((self.root / "service-active").exists())
                self.assertEqual(self.node_identity(), original)
                self.assertFalse(self.calls("alias-helper") + self.calls("insmod"))
                self.assertEqual(sum(call[0] == "stop" for call in self.calls("systemctl")), 1)
                # Let the real child finish before retrying. The production
                # script is unchanged; only its sleep command polls faster.
                (self.root / "release-rmmod").touch()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    try:
                        os.kill(worker, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.01)
                else:
                    self.fail("delayed rmmod did not exit after release")
                self.assertTrue((self.root / "delayed-rmmod-done").exists())
                self.assertEqual(self.node_identity(), original)
                self.assertTrue((self.root / "service-active").exists())
            finally:
                (self.root / "release-rmmod").touch()
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=5)
        self.config.pop("delayed_rmmod")
        (self.root / "config.json").write_text(json.dumps(self.config))
        (self.root / "commands.jsonl").unlink()
        result = self.run_reload()
        self.assert_helper_selection(["--unbind", "--bind"])
        if module == "nvidia_rs_modeset":
            # The standalone script does not persist display-module load intent.
            # A late modeset removal still leaves its alias in the retry snapshot;
            # missing that source must be an honest partial-recovery failure.
            self.assertNotEqual(result.returncode, 0, result)
            self.assertEqual(set(json.loads((self.root / "mounted.json").read_text())),
                             self.wanted - {"nvidia-modeset"})
        else:
            self.assertEqual(result.returncode, 0, result)
            self.assert_snapshot_restored()

    def test_drm_timeout_preserves_nodes_service_and_retry_selection(self):
        self.exercise_display_timeout("nvidia_rs_drm")

    def test_modeset_timeout_preserves_nodes_service_and_retry_selection(self):
        self.exercise_display_timeout("nvidia_rs_modeset")


if __name__ == "__main__":
    unittest.main()
