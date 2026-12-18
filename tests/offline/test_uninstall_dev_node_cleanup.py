#!/usr/bin/env python3
"""Exercise uninstall ordering with relocated paths and fail-closed command stubs.

No host service, module, device, mount, or configuration command is executed.
NV_UNINSTALL_SCRIPT selects the uninstall.sh revision under test. Device cleanup
uses a boundary stub; recovery preflight also runs the actual helper in its
isolated node fixture.
"""

import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


SOURCE = Path(os.environ.get(
    "NV_UNINSTALL_SCRIPT", str(Path(__file__).resolve().parents[2] / "uninstall.sh"),
))

CAPS_SOURCE = Path(os.environ.get(
    "NV_RELOAD_CAPS_HELPER", str(SOURCE.parent / "tools/dev_reload_caps.py"),
))


COMMAND_STUB = r'''
import fcntl
import json
import os
from pathlib import Path
import shutil
import sys

root = Path(os.environ["NV_UNINSTALL_FIXTURE_ROOT"]).resolve()
config = json.loads((root / "config.json").read_text())
name, args = Path(sys.argv[0]).name, sys.argv[1:]

def record(command, arguments):
    protected = command in {"helper", "recovery-check", "rmmod", "modprobe", "install",
                            "depmod", "tee", "udevadm", "umount", "dev-mode", "rm", "rmdir"}
    protected = protected or (command == "systemctl" and arguments[0] in {
        "stop", "start", "disable", "daemon-reload", "enable",
    })
    if protected:
        value = os.environ.get("NV_RS_LIFECYCLE_LOCK_FD", "")
        if not value.isdecimal():
            raise RuntimeError("host mutation has no inherited lifecycle descriptor")
        inherited = os.fstat(int(value))
        lock = root / "run/nvdriver-lifecycle/lock"
        expected = lock.stat()
        if (inherited.st_dev, inherited.st_ino) != (expected.st_dev, expected.st_ino):
            raise RuntimeError("host mutation inherited the wrong lifecycle descriptor")
        with lock.open("r+") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise RuntimeError("host mutation outlived lifecycle exclusion")
        if config.get("pause_before") == command:
            import time
            (root / "mutation-paused").write_text(command)
            deadline = time.monotonic() + 12
            while not (root / "release-mutation").exists():
                if time.monotonic() >= deadline:
                    raise RuntimeError("fixture mutation release timed out")
                time.sleep(0.02)
    with (root / "commands.jsonl").open("a") as stream:
        stream.write(json.dumps({"command": command, "args": arguments}) + "\n")

def inside(value):
    target = Path(os.path.abspath(value))
    if not target.is_relative_to(root) or not target.parent.resolve().is_relative_to(root):
        raise RuntimeError("path outside uninstall fixture: " + str(target))
    return target

def mounts():
    return json.loads((root / "mounts.json").read_text())

def store_mounts(value):
    (root / "mounts.json").write_text(json.dumps(value))

def run():
    global name, args
    is_sudo = name == "sudo"
    privileged = is_sudo or bool(os.environ.get("NV_RS_LIFECYCLE_LOCK_FD"))
    if is_sudo:
        while args and args[0] in ("-n", "--"):
            args.pop(0)
        if not args:
            raise RuntimeError("empty sudo invocation")
        name, args = args[0], args[1:]
        if name == "python3":
            if len(args) < 3 or inside(args[0]) != root / "tools/dev_reload_caps.py" or args[1:3] != ["lifecycle", "uninstall"]:
                raise RuntimeError("unexpected lifecycle invocation")
            os.execv(sys.executable, [sys.executable, *args])
        if name not in {"bash", "systemctl", "umount", "rmmod", "rm", "rmdir",
                        "depmod", "tee", "udevadm", "fuser"}:
            raise RuntimeError("unexpected privileged command: " + name)
    if name == "bash":
        if len(args) == 2 and inside(args[0]) == root / "uninstall.sh" and args[1] == "--nv-rs-lifecycle-locked":
            os.execv(os.environ["NV_FIXTURE_REAL_BASH"], [os.environ["NV_FIXTURE_REAL_BASH"], *args])
        if not privileged or len(args) != 2 or inside(args[0]) != root / "tools/bind_dev_nodes.sh" or args[1] not in ("--check-recovery", "--unbind"):
            raise RuntimeError("unexpected helper invocation")
        if args[1] == "--check-recovery":
            record("recovery-check", [args[1]])
            runner = config.get("recovery_runner")
            if runner:
                import subprocess
                result = subprocess.run([sys.executable, str(inside(runner))], text=True,
                                        capture_output=True, timeout=12,
                                        pass_fds=(int(os.environ["NV_RS_LIFECYCLE_LOCK_FD"]),))
                sys.stdout.write(result.stdout)
                sys.stderr.write(result.stderr)
                return result.returncode
            if config.get("recovery_error"):
                print("fixture: reload recovery is still pending or locked", file=sys.stderr)
                return 9
            return 0
        record("helper", [args[1]])
        caps = root / "dev/nvidia-caps"
        if config.get("helper_error") or ((root / "sys/module/nvidia").exists() and not config.get("presence_markers")) or any(
                (caps / ("nvidia-cap" + str(minor))).is_symlink() for minor in (1, 2, 4323)):
            print("fixture: capability path ownership or cleanup is unconfirmed", file=sys.stderr)
            return 9
        if config.get("partial_helper_failure"):
            (caps / "nvidia-cap1").unlink(missing_ok=True)
            print("fixture: later capability cleanup failed", file=sys.stderr)
            return 9
        for minor in (1, 2, 4323):
            (caps / ("nvidia-cap" + str(minor))).unlink(missing_ok=True)
        for alias in ("nvidia0", "nvidiactl", "nvidia-uvm", "nvidia-modeset"):
            target = root / "dev" / alias
            if target.exists() and not target.is_symlink() and target.stat().st_size == 0:
                target.unlink()
        store_mounts([])
        return 0

    record(name, args)
    if name == "systemctl":
        if args == ["show", "--property=LoadState", "--value", "nvdriver-devnodes.service"]:
            if config.get("unit_inspection_error"):
                print("fixture: service manager unavailable", file=sys.stderr)
                return 1
            print(config.get("load_state", "loaded"))
            return 0
        if args == ["show", "--property=ActiveState", "--value", "nvdriver-devnodes.service"]:
            if config.get("unit_activity_error"):
                print("fixture: cannot inspect service activity", file=sys.stderr)
                return 1
            print(config.get("active_state", "inactive"))
            return 0
        if not privileged:
            raise RuntimeError("unprivileged service mutation")
        if args == ["stop", "nvidia-persistenced"]:
            (root / "persistence-active").unlink(missing_ok=True)
        elif args == ["stop", "nvdriver-devnodes.service"]:
            if config.get("service_stop_error"):
                print("fixture: ExecStop cleanup failed", file=sys.stderr)
                return 9
            if config.get("load_state") == "not-found":
                return 5
            if config.get("legacy_exec_stop") and config.get("active_state") == "active":
                remaining = [str(minor) for minor in (1, 2, 4323)
                             if os.path.lexists(root / "dev/nvidia-caps" / ("nvidia-cap" + str(minor)))]
                record("legacy-exec-stop", remaining)
                for minor in (1, 2, 4323):
                    (root / "dev/nvidia-caps" / ("nvidia-cap" + str(minor))).unlink(missing_ok=True)
            # An inactive unit's stop is successful without running ExecStop.
            # Leave nodes for the explicit helper call to discover and retire.
            (root / "devnodes-active").unlink(missing_ok=True)
        elif args not in (["disable", "nvdriver-devnodes.service"], ["daemon-reload"]):
            raise RuntimeError("unexpected systemctl arguments")
        return 0
    if name in ("is-char", "stat"):
        if name == "stat" and (len(args) != 3 or args[:2] != ["-Lc", "%t:%T"]):
            raise RuntimeError("unexpected stat arguments")
        if name == "is-char" and len(args) != 1:
            raise RuntimeError("unexpected char predicate arguments")
        target = inside(args[-1])
        if name == "stat" and config.get("stat_error") == target.name:
            print("fixture: cannot inspect device number", file=sys.stderr)
            return 1
        try:
            resolved = target.resolve(strict=True)
        except FileNotFoundError:
            return 1
        if not resolved.is_relative_to(root):
            raise RuntimeError("device metadata outside fixture")
        rdev = config.get("rdev", {}).get(str(resolved.relative_to(root)))
        if rdev is None:
            return 1
        if name == "stat":
            print(rdev)
        return 0
    if name == "lsmod":
        for module in sorted((root / "sys/module").iterdir()):
            if module.is_dir():
                print(module.name + " 1 0")
        return 0
    if name == "mountpoint":
        target = inside(args[-1])
        if config.get("mountpoint_error") == target.name:
            return 1
        return 0 if target.name in mounts() else 32
    if name == "umount" and privileged:
        target = inside(args[-1])
        if target.parent != root / "dev":
            raise RuntimeError("unexpected mount target")
        if config.get("umount_error") == target.name:
            return 9
        current = mounts()
        if target.name not in current:
            return 32
        current.remove(target.name)
        store_mounts(current)
        return 0
    if name == "fuser" and privileged:
        if not args or args[0] != "-s":
            raise RuntimeError("unexpected fuser arguments")
        for value in args[1:]:
            target = inside(value)
            if target.parent != root / "dev":
                raise RuntimeError("unexpected fuser path")
        return 0 if args == ["-s", str(root / "dev/null")] else 1
    if name == "tee" and privileged:
        if len(args) != 1:
            raise RuntimeError("unexpected tee arguments")
        target = inside(args[0])
        if target not in (root / "sys/bus/pci/drivers/nvidia_rs/unbind", root / "sys/bus/pci/drivers/nvidia_rs/bind"):
            raise RuntimeError("unexpected PCI fixture write")
        value = sys.stdin.read()
        if value != "0000:01:00.0\n":
            raise RuntimeError("unexpected PCI identity")
        target.write_text(value)
        sys.stdout.write(value)
        return 0
    if name == "rmmod" and privileged:
        if len(args) != 1 or args[0] != "nvidia_rs":
            raise RuntimeError("unexpected module removal")
        shutil.rmtree(root / "sys/module/nvidia_rs")
        return 0
    if name == "rm" and privileged:
        values = [value for value in args if not value.startswith("-")]
        if len(values) != 1:
            raise RuntimeError("unexpected rm arguments")
        target = inside(values[0])
        allowed = {
            root / "lib/modules/fixture-kernel/updates/nvdriver",
            root / "etc/modprobe.d/nvdriver.conf", root / "etc/modules-load.d/nvdriver.conf",
            root / "etc/udev/rules.d/70-nvdriver.rules",
            root / "usr/local/sbin/nvdriver-bind-dev-nodes", root / "usr/local/sbin/nvdriver-cdi-patch",
            root / "etc/systemd/system/nvidia-cdi-refresh.service.d/10-nvdriver-dev-char.conf",
            root / "etc/systemd/system/nvdriver-devnodes.service",
            root / "usr/local/bin/nvdriverctl",
        }
        allowed.update(root / "usr/local/share/nvdriver/tools" / tool for tool in (
            "dev_mode.sh", "dev_health.sh", "dev_reload.sh", "dev_reload_state.py", "bind_dev_nodes.sh",
        ))
        if target.parent == root / "dev" and target.name in ("nvidia0", "nvidia1", "nvidiactl", "nvidia-uvm", "nvidia-modeset"):
            allowed.add(target)
        if target not in allowed:
            raise RuntimeError("unexpected removal target: " + str(target))
        if config.get("remove_error") == target.relative_to(root).as_posix():
            print("fixture: installed file removal failed", file=sys.stderr)
            return 9
        if target.is_dir() and not target.is_symlink():
            if "-rf" not in args:
                raise RuntimeError("unexpected directory removal")
            shutil.rmtree(target)
        else:
            target.unlink(missing_ok="-f" in args)
        return 0
    if name == "rmdir" and privileged:
        target = inside(args[-1])
        if target not in {
            root / "etc/systemd/system/nvidia-cdi-refresh.service.d",
            root / "usr/local/share/nvdriver/tools", root / "usr/local/share/nvdriver",
        }:
            raise RuntimeError("unexpected rmdir target")
        try:
            target.rmdir()
        except OSError:
            return 1
        return 0
    if name == "depmod" and privileged and args == ["-a", "fixture-kernel"]:
        return 0
    if name == "udevadm" and privileged and args == ["control", "--reload-rules"]:
        return 0
    raise RuntimeError("unexpected fixture command: " + repr([name, *args]))

try:
    sys.exit(run())
except Exception as error:
    record("fixture-refusal", [str(error)])
    print("fixture refusal: " + str(error), file=sys.stderr)
    sys.exit(97)
'''


class UninstallDeviceNodeCleanupTests(unittest.TestCase):
    def setUp(self):
        self.bash = shutil.which("bash")
        if self.bash is None:
            self.skipTest("Bash is required")
        folder = tempfile.TemporaryDirectory(prefix="nv-uninstall-cleanup-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        for name in ("bin", "tools", "dev/nvidia-caps", "sys/module/nvidia_rs",
                     "sys/bus/pci/drivers/nvidia_rs/0000:01:00.0", "proc",
                     "lib/modules/fixture-kernel/updates/nvdriver", "usr/local/sbin"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        self.module_file = self.root / "lib/modules/fixture-kernel/updates/nvdriver/nvidia_rs.ko"
        self.module_file.write_text("fixture module, never loaded\n")
        self.unit = self.root / "etc/systemd/system/nvdriver-devnodes.service"
        self.installed_helper = self.root / "usr/local/sbin/nvdriver-bind-dev-nodes"
        for target in (self.unit, self.installed_helper,
                       self.root / "etc/modprobe.d/nvdriver.conf",
                       self.root / "etc/modules-load.d/nvdriver.conf",
                       self.root / "etc/udev/rules.d/70-nvdriver.rules"):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("fixture installed configuration\n")
        self.repo_helper = self.root / "tools/bind_dev_nodes.sh"
        self.repo_helper.write_text("#!/bin/sh\n# sudo dispatches the fixture helper API.\n")
        (self.root / "dev/null").touch()
        for alias in ("nvidia0", "nvidiactl"):
            (self.root / "dev" / alias).touch()
        (self.root / "mounts.json").write_text(json.dumps(["nvidia0"]))
        self.caps = [self.root / "dev/nvidia-caps" / f"nvidia-cap{minor}" for minor in (1, 2, 4323)]
        for cap in self.caps:
            cap.write_text("fixture owned capability\n")
        self.sentinel = self.root / "foreign-owner"
        self.sentinel.write_text("preserve this owner\n")
        self.unrelated = self.root / "dev/nvidia-caps/unrelated-link"
        self.unrelated.symlink_to(self.sentinel)
        self.unrelated_inode = self.unrelated.lstat().st_ino
        (self.root / "persistence-active").touch()
        source = SOURCE.read_text()
        for prefix in ("dev", "sys", "proc", "etc", "lib", "usr", "var"):
            source = source.replace("/" + prefix + "/", str(self.root / prefix) + "/")
        self.script = self.root / "uninstall.sh"
        import re
        source = re.sub(r'\[ -c "(\$[^"\n]+)" \]', r'is-char "\1"', source)
        self.script.write_text(source)
        stub = self.root / "command_stub.py"
        stub.write_text("#!" + sys.executable + "\n" + COMMAND_STUB)
        stub.chmod(0o700)
        for name in ("sudo", "systemctl", "lsmod", "mountpoint", "udevadm", "stat", "is-char",
                     "bash", "umount", "rmmod", "rm", "rmdir", "depmod", "tee", "fuser"):
            (self.root / "bin" / name).symlink_to(stub)
        for name in ("dirname", "grep", "cat", "awk", "cmp", "readlink"):
            executable = shutil.which(name)
            if executable is None:
                self.skipTest("missing read utility: " + name)
            (self.root / "bin" / name).symlink_to(executable)
        self.bash_env = self.root / "bash_env"
        self.bash_env.write_text('''[() {
  if [[ $# -eq 3 && "$1" == -c && "$3" == ']' ]]; then
    "$NV_UNINSTALL_FIXTURE_ROOT/bin/is-char" "$2"
  else
    builtin [ "$@"
  fi
}
''')
        (self.root / "bin/python3").symlink_to(sys.executable)
        (self.root / "run").mkdir(exist_ok=True)
        companion = CAPS_SOURCE.read_text()
        companion = companion.replace("OWNER_UID = 0", "OWNER_UID = " + str(os.geteuid()))
        companion = companion.replace('SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"',
                                      "SYSTEM_PATH = " + repr(str(self.root / "bin")))
        for prefix in ("run", "dev", "sys", "proc", "etc", "lib", "usr", "var"):
            companion = companion.replace("/" + prefix + "/", str(self.root / prefix) + "/")
        (self.root / "tools/dev_reload_caps.py").write_text(companion)
        self.config = {"load_state": "loaded"}

    def environment(self, **overrides):
        return {
            "PATH": str(self.root / "bin"), "LC_ALL": "C", "PYTHONNOUSERSITE": "1",
            "NV_FIXTURE_REAL_BASH": self.bash,
            "NV_UNINSTALL_FIXTURE_ROOT": str(self.root), "BASH_ENV": str(self.bash_env), **overrides,
        }

    def invoke(self, *, arguments=(), **overrides):
        (self.root / "config.json").write_text(json.dumps(self.config))
        environment = self.environment(**overrides)
        result = subprocess.run([self.bash, str(self.script), *arguments], cwd=self.root, env=environment,
                                text=True, capture_output=True, timeout=15)
        log = self.root / "commands.jsonl"
        self.events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        self.assertFalse([event for event in self.events if event["command"] == "fixture-refusal"],
                         (result, self.events))
        return result

    def calls(self, command):
        return [event for event in self.events if event["command"] == command]

    def install_development_tools(self):
        installed = {}
        for name in ("nvdriverctl", "dev_mode.sh", "dev_health.sh", "dev_reload.sh",
                     "dev_reload_state.py", "bind_dev_nodes.sh"):
            source = self.root / "tools" / name
            if not source.exists():
                source.write_text("fixture source for " + name + "\n")
            directory = "usr/local/bin" if name == "nvdriverctl" else "usr/local/share/nvdriver/tools"
            target = self.root / directory / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())
            installed[name] = target
        return installed

    def test_matching_development_tools_are_removed_and_custom_files_remain(self):
        installed = self.install_development_tools()
        custom = self.root / "usr/local/share/nvdriver/tools/custom-helper.py"
        custom.write_text("preserve custom helper\n")
        result = self.invoke(UNLOAD="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(not target.exists() for target in installed.values()))
        self.assertEqual(custom.read_text(), "preserve custom helper\n")
        custom.unlink()
        repeated = self.invoke(UNLOAD="0")
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertFalse((self.root / "usr/local/share/nvdriver").exists())

    def test_changed_or_linked_development_tools_are_preserved(self):
        installed = self.install_development_tools()
        changed = installed["dev_mode.sh"]
        changed.write_text("user modification or an older installed version\n")
        linked = installed["nvdriverctl"]
        self.sentinel.write_bytes(linked.read_bytes())
        linked.unlink()
        linked.symlink_to(self.sentinel)
        result = self.invoke(UNLOAD="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(changed.read_text(), "user modification or an older installed version\n")
        self.assertTrue(linked.is_symlink())
        self.assertEqual(self.sentinel.read_bytes(), (self.root / "tools/nvdriverctl").read_bytes())
        for target in (changed, linked):
            self.assertIn("preserving changed or unverified development tool: " + str(target), result.stderr)
        self.assertTrue(all(not target.exists() for name, target in installed.items()
                            if name not in ("nvdriverctl", "dev_mode.sh")))

    def test_development_tool_parent_links_preserve_redirected_files(self):
        installed = self.install_development_tools()
        shared = self.root / "usr/local/share/nvdriver"
        for directory in (shared, shared / "tools"):
            with self.subTest(directory=directory.name):
                retained = self.root / ("custom-" + directory.name)
                directory.rename(retained)
                directory.symlink_to(retained, target_is_directory=True)
                result = self.invoke(UNLOAD="0")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(directory.is_symlink())
                for name, target in installed.items():
                    if name != "nvdriverctl":
                        self.assertEqual(target.read_bytes(), (self.root / "tools" / name).read_bytes())
                directory.unlink()
                retained.rename(directory)

    def test_cleanup_refusal_retains_installed_development_tools(self):
        installed = self.install_development_tools()
        self.config["helper_error"] = True
        result = self.invoke(UNLOAD="0")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(all(target.exists() for target in installed.values()))
        self.assertNotIn("== remove matching development tools ==", result.stdout)

    def test_development_tool_removal_error_is_not_reported_as_success(self):
        installed = self.install_development_tools()
        self.config["remove_error"] = "usr/local/bin/nvdriverctl"
        result = self.invoke(UNLOAD="0")
        self.assertEqual(result.returncode, 9, result.stderr)
        self.assertTrue(all(target.exists() for target in installed.values()))
        self.assertNotIn("nvdriver uninstalled.", result.stdout)

    def remove_install_markers(self):
        self.unit.unlink()
        self.installed_helper.unlink()
        self.config["load_state"] = "not-found"

    def prepare_stock_rollback(self):
        (self.root / "sys/module/nvidia").mkdir()
        (self.root / "sys/module/nvidia/initstate").write_text("live\n")
        (self.root / "sys/bus/pci/drivers/nvidia").mkdir()
        (self.root / "mounts.json").write_text("[]")
        self.config["active_state"] = "inactive"
        self.config["rdev"] = {
            "dev/nvidiactl": "c3:ff", "dev/nvidia0": "c3:0",
            "dev/nvidia-rs-rmapi-ctl": "a:7c", "dev/nvidia-rs-rmapi-gpu0": "a:7d",
        }
        for relative in self.config["rdev"]:
            (self.root / relative).touch()

    def assert_recovery_preserved(self, result, *, markers=True, core=True):
        self.assertNotEqual(result.returncode, 0, result)
        self.assertNotIn("nvdriver uninstalled.", result.stdout)
        self.assertTrue(self.module_file.exists())
        if markers:
            self.assertTrue(self.unit.exists())
            self.assertTrue(self.installed_helper.exists())
        if core:
            self.assertTrue((self.root / "sys/module/nvidia_rs").exists())
        self.assertFalse(self.calls("rmmod") + self.calls("tee") + self.calls("depmod"))
        self.assertFalse(self.calls("rm"), "failure must precede removing installed recovery files")

    def assert_unrelated_preserved(self):
        self.assertTrue(self.unrelated.is_symlink())
        self.assertEqual(self.unrelated.lstat().st_ino, self.unrelated_inode)
        self.assertEqual(self.sentinel.read_text(), "preserve this owner\n")

    def test_recovery_refusal_precedes_service_and_device_changes(self):
        self.config["recovery_error"] = True
        before = {path: path.lstat().st_ino for path in self.caps}
        for unload in ("0", "1"):
            with self.subTest(unload=unload):
                result = self.invoke(UNLOAD=unload)
                self.assert_recovery_preserved(result)
                self.assertTrue((self.root / "persistence-active").exists())
                self.assertEqual(json.loads((self.root / "mounts.json").read_text()), ["nvidia0"])
                self.assertEqual(before, {path: path.lstat().st_ino for path in self.caps})
                self.assertFalse(self.calls("systemctl") + self.calls("helper") + self.calls("umount"))
                self.assertIn("reload recovery checks failed", result.stderr)

    def test_busy_lifecycle_refuses_before_service_or_device_changes(self):
        directory = self.root / "run/nvdriver-lifecycle"
        directory.mkdir(mode=0o700)
        lock = directory / "lock"
        lock.touch(mode=0o600)
        with lock.open("r+") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for unload in ("0", "1"):
                with self.subTest(unload=unload):
                    result = self.invoke(UNLOAD=unload)
                    self.assert_recovery_preserved(result)
                    self.assertIn("another lifecycle or reload transaction", result.stderr)
                    self.assertFalse(self.calls("systemctl") + self.calls("helper") + self.calls("recovery-check"))
                    self.assertTrue((self.root / "persistence-active").exists())

    def test_internal_phase_flag_requires_an_inherited_lifecycle_lock(self):
        result = self.invoke(arguments=("--nv-rs-lifecycle-locked",),
                             NV_RS_LIFECYCLE_LOCK_FD="99")
        self.assert_recovery_preserved(result)
        self.assertFalse(self.calls("systemctl") + self.calls("helper") + self.calls("recovery-check"))
        self.assertTrue((self.root / "persistence-active").exists())

    def test_lifecycle_still_excludes_reload_after_device_cleanup(self):
        self.config["pause_before"] = "rm"
        (self.root / "config.json").write_text(json.dumps(self.config))
        environment = self.environment(UNLOAD="0")
        process = subprocess.Popen([self.bash, str(self.script)], cwd=self.root, env=environment,
                                   text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 8
            while not (self.root / "mutation-paused").exists():
                if process.poll() is not None or time.monotonic() >= deadline:
                    self.fail("uninstaller did not reach module-file retirement")
                time.sleep(0.02)
            self.assertFalse(any(cap.exists() for cap in self.caps))
            self.assertTrue(self.module_file.exists())
            before = (self.root / "commands.jsonl").read_bytes()
            retry = subprocess.run([sys.executable, str(self.root / "tools/dev_reload_caps.py"),
                                    "run", "0000:01:00.0", "", "--", "--check"],
                                   cwd=self.root, env=environment, text=True, capture_output=True, timeout=5)
            self.assertEqual(retry.returncode, 2, retry)
            self.assertIn("another lifecycle or reload transaction", retry.stderr)
            self.assertEqual((self.root / "commands.jsonl").read_bytes(), before)
        finally:
            (self.root / "release-mutation").touch()
            stdout, stderr = process.communicate(timeout=15)
        self.assertEqual(process.returncode, 0, (stdout, stderr))
        self.assertIn("nvdriver uninstalled.", stdout)
        self.assertTrue((self.root / "sys/module/nvidia_rs").exists())

    def test_recovery_refusal_cannot_be_bypassed_by_stock_rollback(self):
        self.prepare_stock_rollback()
        self.config["recovery_error"] = True
        result = self.invoke()
        self.assert_recovery_preserved(result)
        self.assertTrue((self.root / "persistence-active").exists())
        self.assertFalse(self.calls("systemctl") + self.calls("mountpoint") + self.calls("helper"))
        self.assertTrue(all(cap.exists() for cap in self.caps))

    def test_recovery_refusal_cannot_be_bypassed_by_absent_core(self):
        self.remove_install_markers()
        shutil.rmtree(self.root / "sys/module/nvidia_rs")
        self.config["recovery_error"] = True
        result = self.invoke()
        self.assert_recovery_preserved(result, markers=False, core=False)
        self.assertTrue((self.root / "persistence-active").exists())
        self.assertFalse(self.calls("systemctl") + self.calls("mountpoint") + self.calls("helper"))
        self.assertEqual(json.loads((self.root / "mounts.json").read_text()), ["nvidia0"])

    def test_real_helper_recovery_gate_blocks_both_journals_and_busy_locks(self):
        # Execute the actual coordination helper through its isolated command
        # harness. The rest of uninstall retains its fail-closed boundary stubs.
        import fcntl
        import importlib.util

        fixture_source = Path(os.environ.get(
            "NV_BIND_NODE_FIXTURE",
            SOURCE.parent / "tests/offline/test_bind_dev_nodes_selection.py",
        ))
        spec = importlib.util.spec_from_file_location("uninstall_recovery_nodes", fixture_source)
        node_tests = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(node_tests)
        node_tests.SOURCE = Path(os.environ.get(
            "NV_BIND_NODE_SCRIPT", SOURCE.parent / "tools/bind_dev_nodes.sh",
        ))
        nodes = node_tests.AliasSelectionTests()
        self.addCleanup(nodes.doCleanups)
        nodes.setUp()
        node_environment = {
            key: value for key, value in nodes.env.items()
            if key.startswith("NODE_") or key in {"PATH", "BASH_ENV", "LC_ALL", "LANG"}
        }
        runner = self.root / "real-recovery-runner.py"
        runner.write_text(
            "import json, subprocess, sys\n"
            "result = subprocess.run(" +
            repr([nodes.bash, str(nodes.script), "--check-recovery"]) +
            ", env=json.loads(" + repr(json.dumps(node_environment)) +
            "), text=True, capture_output=True, timeout=10)\n"
            "sys.stdout.write(result.stdout)\n"
            "sys.stderr.write(result.stderr)\n"
            "sys.exit(result.returncode)\n"
        )
        self.config["recovery_runner"] = str(runner)
        initial_nodes = nodes.unselected()
        for namespace in ("nvdriver-dev-reload-caps", "nvidia-rs-dev-reload"):
            state = nodes.root / "run" / namespace
            state.mkdir(mode=0o700, exist_ok=True)
            for fault in ("pending-journal", "busy-lock"):
                with self.subTest(namespace=namespace, fault=fault):
                    journal = state / "journal.json"
                    descriptor = None
                    if fault == "pending-journal":
                        journal.write_bytes(b'{"cleanup_pending":true}\n')
                        saved = journal.read_bytes()
                    else:
                        descriptor = os.open(state / "lock", os.O_RDWR | os.O_CREAT, 0o600)
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        result = self.invoke()
                        self.assert_recovery_preserved(result)
                        self.assertTrue((self.root / "persistence-active").exists())
                        self.assertFalse(self.calls("systemctl") + self.calls("helper") + self.calls("umount"))
                        self.assertEqual(nodes.unselected(), initial_nodes)
                        self.assertNotIn("fixture refusal:", result.stderr)
                        if fault == "pending-journal":
                            self.assertEqual(journal.read_bytes(), saved)
                            self.assertIn("recovery journal exists", result.stderr)
                        else:
                            self.assertIn("cannot acquire reload transaction lock", result.stderr)
                    finally:
                        if descriptor is not None:
                            os.close(descriptor)
                        journal.unlink(missing_ok=True)
        # Clearing the known fences permits the same executable path to pass;
        # this rules out an unknown-option or broken-harness false positive.
        result = self.invoke(UNLOAD="0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("nvdriver uninstalled.", result.stdout)
        self.assertEqual(nodes.unselected(), initial_nodes)

    def test_inactive_loaded_unit_still_requires_explicit_cleanup_before_unload(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result)
        stop = {"command": "systemctl", "args": ["stop", "nvdriver-devnodes.service"]}
        helper = {"command": "helper", "args": ["--unbind"]}
        self.assertEqual(self.calls("helper"), [helper])
        self.assertLess(self.events.index(helper), self.events.index(stop))
        self.assertLess(self.events.index(helper), self.events.index(self.calls("tee")[0]))
        self.assertLess(self.events.index(helper), self.events.index(self.calls("rmmod")[0]))
        self.assertLess(self.events.index(helper), self.events.index(self.calls("rm")[0]))
        self.assertTrue(all(not cap.exists() for cap in self.caps))
        self.assertFalse(self.module_file.exists() or self.unit.exists() or self.installed_helper.exists())
        self.assertIn("nvdriver uninstalled.", result.stdout)
        self.assert_unrelated_preserved()

    def test_failed_service_stop_preserves_driver_and_recovery_files(self):
        self.config["service_stop_error"] = True
        result = self.invoke()
        self.assert_recovery_preserved(result)
        self.assertEqual(len(self.calls("helper")), 1)
        self.assertTrue(all(not cap.exists() for cap in self.caps))
        self.assertLess(self.events.index(self.calls("helper")[0]), self.events.index(
            {"command": "systemctl", "args": ["stop", "nvdriver-devnodes.service"]}))

    def test_service_inspection_error_is_not_treated_as_a_missing_unit(self):
        self.config["unit_inspection_error"] = True
        result = self.invoke()
        self.assert_recovery_preserved(result)
        self.assertFalse(self.calls("helper"))
        self.assertNotIn({"command": "systemctl", "args": ["stop", "nvdriver-devnodes.service"]}, self.events)

    def test_unknown_or_empty_unit_load_state_fails_before_cleanup(self):
        for state in ("", "error", "bad-setting", "loaded\nnot-found"):
            with self.subTest(state=state):
                self.config["load_state"] = state
                result = self.invoke()
                self.assert_recovery_preserved(result)
                self.assertFalse(self.calls("helper"))

    def test_missing_unit_is_benign_but_installed_helper_still_requires_cleanup(self):
        self.unit.unlink()
        self.config["load_state"] = "not-found"
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(len(self.calls("helper")), 1)
        self.assertNotIn({"command": "systemctl", "args": ["stop", "nvdriver-devnodes.service"]}, self.events)
        self.assertTrue(all(not cap.exists() for cap in self.caps))

    def test_without_systemd_manual_core_installation_is_cleaned_before_unload(self):
        self.remove_install_markers()
        (self.root / "bin/systemctl").unlink()
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result)
        self.assertFalse(self.calls("systemctl"))
        self.assertEqual(len(self.calls("helper")), 1)
        self.assertLess(self.events.index(self.calls("helper")[0]), self.events.index(self.calls("rmmod")[0]))
        self.assertTrue(all(not cap.exists() for cap in self.caps))

    def test_stock_driver_opt_out_preserves_foreign_nodes_and_skips_caps_cleanup(self):
        self.remove_install_markers()
        self.prepare_stock_rollback()
        self.caps[0].unlink()
        self.caps[0].symlink_to(self.sentinel)
        control = self.root / "dev/nvidiactl"
        control.unlink()
        control.symlink_to(self.sentinel)
        before = {path: path.lstat().st_ino for path in [*self.caps, control]}
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result)
        self.assertFalse(self.calls("helper") + self.calls("umount"))
        self.assertEqual(before, {path: path.lstat().st_ino for path in before})
        self.assertTrue((self.root / "sys/module/nvidia").exists())
        self.assertEqual([event["args"] for event in self.calls("rmmod")], [["nvidia_rs"]])
        self.assert_unrelated_preserved()

    def test_installer_markers_allow_verified_inactive_stock_rollback(self):
        self.prepare_stock_rollback()
        self.config["legacy_exec_stop"] = True
        self.caps[0].unlink()
        self.caps[0].symlink_to(self.sentinel)
        preserved = [*self.caps, self.root / "dev/nvidia0", self.root / "dev/nvidiactl"]
        before = {path: path.lstat().st_ino for path in preserved}
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result)
        self.assertFalse(self.calls("helper") + self.calls("umount") + self.calls("legacy-exec-stop"))
        self.assertNotIn({"command": "systemctl", "args": ["stop", "nvdriver-devnodes.service"]}, self.events)
        self.assertEqual(before, {path: path.lstat().st_ino for path in preserved})
        self.assertFalse(self.unit.exists() or self.installed_helper.exists())
        self.assertFalse((self.root / "etc/modprobe.d/nvdriver.conf").exists())
        self.assertTrue((self.root / "sys/module/nvidia").exists())
        self.assertTrue(all("--nofollow" in event["args"] for event in self.calls("mountpoint")))
        self.assert_unrelated_preserved()

    def test_stock_rollback_rejects_mounted_alias_or_mount_inspection_failure(self):
        self.prepare_stock_rollback()
        for failure in ("mounted", "inspection"):
            with self.subTest(failure=failure):
                (self.root / "mounts.json").write_text(json.dumps(["nvidia0"] if failure == "mounted" else []))
                if failure == "inspection":
                    self.config["mountpoint_error"] = "nvidia0"
                result = self.invoke()
                self.assert_recovery_preserved(result)
                self.assertFalse(self.calls("helper") + self.calls("umount"))
                self.assertNotIn({"command": "systemctl", "args": ["stop", "nvdriver-devnodes.service"]}, self.events)

    def test_stock_rollback_requires_confirmed_inactive_unit(self):
        self.prepare_stock_rollback()
        self.config["legacy_exec_stop"] = True
        for state in ("active", "activating", "failed", "", "inspection-error"):
            with self.subTest(state=state):
                self.config["active_state"] = state
                self.config["unit_activity_error"] = state == "inspection-error"
                result = self.invoke(UNLOAD="0")
                self.assert_recovery_preserved(result)
                self.assertFalse(self.calls("helper") + self.calls("legacy-exec-stop"))
                self.assertNotIn({"command": "systemctl", "args": ["stop", "nvdriver-devnodes.service"]}, self.events)
                self.assertTrue(all(cap.exists() for cap in self.caps))

    def test_stock_rollback_rejects_unmounted_alias_addressing_our_source(self):
        self.prepare_stock_rollback()
        control = self.root / "dev/nvidiactl"
        for kind in ("native-character", "legacy-symlink"):
            with self.subTest(kind=kind):
                if kind == "native-character":
                    self.config["rdev"]["dev/nvidiactl"] = self.config["rdev"]["dev/nvidia-rs-rmapi-ctl"]
                else:
                    control.unlink()
                    control.symlink_to(self.root / "dev/nvidia-rs-rmapi-ctl")
                inode = control.lstat().st_ino
                result = self.invoke()
                self.assert_recovery_preserved(result)
                self.assertEqual(control.lstat().st_ino, inode)
                self.assertFalse(self.calls("helper") + self.calls("umount"))
                self.assertNotIn({"command": "systemctl", "args": ["stop", "nvdriver-devnodes.service"]}, self.events)

    def test_stock_rollback_device_inspection_failure_preserves_recovery_files(self):
        self.prepare_stock_rollback()
        self.config["stat_error"] = "nvidiactl"
        result = self.invoke()
        self.assert_recovery_preserved(result)
        self.assertFalse(self.calls("helper"))
        self.assertNotIn({"command": "systemctl", "args": ["stop", "nvdriver-devnodes.service"]}, self.events)

    def test_legacy_exec_stop_cannot_delete_foreign_caps_before_checkout_guard(self):
        self.config.update(active_state="active", legacy_exec_stop=True)
        self.caps[0].unlink()
        self.caps[0].symlink_to(self.sentinel)
        inode = self.caps[0].lstat().st_ino
        result = self.invoke(UNLOAD="0")
        self.assert_recovery_preserved(result)
        self.assertEqual(len(self.calls("helper")), 1)
        self.assertFalse(self.calls("legacy-exec-stop"))
        self.assertNotIn({"command": "systemctl", "args": ["stop", "nvdriver-devnodes.service"]}, self.events)
        self.assertEqual(self.caps[0].lstat().st_ino, inode)
        self.assert_unrelated_preserved()

    def test_checkout_cleanup_retires_owned_caps_before_legacy_exec_stop(self):
        self.config.update(active_state="active", legacy_exec_stop=True)
        result = self.invoke(UNLOAD="0")
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(self.calls("legacy-exec-stop"), [{"command": "legacy-exec-stop", "args": []}])
        self.assertLess(self.events.index(self.calls("helper")[0]), self.events.index(self.calls("legacy-exec-stop")[0]))
        self.assertTrue(all(not cap.exists() for cap in self.caps))
        self.assertFalse(self.unit.exists() or self.installed_helper.exists())
        self.assertTrue((self.root / "sys/module/nvidia_rs").exists())
        self.assertFalse(self.calls("rmmod") + self.calls("tee"))
        self.assert_unrelated_preserved()

    def test_presence_markers_do_not_skip_owned_capability_cleanup(self):
        self.remove_install_markers()
        self.config["presence_markers"] = True
        for module in ("nvidia", "nvidia_uvm"):
            directory = self.root / "sys/module" / module
            directory.mkdir()
            (directory / "initstate").write_text("live\n")
        (self.root / "proc/devices").write_text("Character devices:\nBlock devices:\n")
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual([event["args"] for event in self.calls("helper")], [["--unbind"]])
        self.assertTrue(all(not cap.exists() for cap in self.caps))

    def test_unknown_marker_state_refuses_before_cleanup_or_removal(self):
        self.remove_install_markers()
        directory = self.root / "sys/module/nvidia"
        directory.mkdir()
        (directory / "initstate").write_text("coming\n")
        result = self.invoke()
        self.assert_recovery_preserved(result, markers=False)
        self.assertFalse(self.calls("helper"))
        self.assertTrue(all(cap.exists() for cap in self.caps))

    def test_registered_stock_uvm_retains_its_nodes_without_pci_provider(self):
        self.remove_install_markers()
        (self.root / "mounts.json").write_text("[]")
        directory = self.root / "sys/module/nvidia_uvm"
        directory.mkdir()
        (directory / "initstate").write_text("live\n")
        (self.root / "proc/devices").write_text(
            "Character devices:\n241 nvidia-uvm\nBlock devices:\n")
        before = {path: path.lstat().st_ino for path in self.caps}
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result)
        self.assertFalse(self.calls("helper") + self.calls("umount"))
        self.assertEqual(before, {path: path.lstat().st_ino for path in before})
        self.assertTrue(directory.exists())

    def test_foreign_caps_cleanup_failure_keeps_driver_and_recovery_files(self):
        self.caps[0].unlink()
        self.caps[0].symlink_to(self.sentinel)
        inode = self.caps[0].lstat().st_ino
        result = self.invoke()
        self.assert_recovery_preserved(result)
        self.assertEqual([event["args"] for event in self.calls("helper")], [["--unbind"]])
        self.assertEqual(self.caps[0].lstat().st_ino, inode)
        self.assert_unrelated_preserved()

    def test_partial_cleanup_failure_keeps_remaining_paths_and_recovery_files(self):
        self.config["partial_helper_failure"] = True
        result = self.invoke()
        self.assert_recovery_preserved(result)
        self.assertFalse(self.caps[0].exists())
        self.assertTrue(self.caps[1].exists() and self.caps[2].exists())
        self.assert_unrelated_preserved()

    def test_missing_checkout_helper_cannot_silently_remove_recovery_tools(self):
        self.repo_helper.unlink()
        result = self.invoke()
        self.assert_recovery_preserved(result)
        self.assertFalse(self.calls("helper"))

    def test_unload_opt_out_does_not_bypass_cleanup_failure(self):
        self.config["helper_error"] = True
        result = self.invoke(UNLOAD="0")
        self.assert_recovery_preserved(result)
        self.assertEqual(len(self.calls("helper")), 1)

    def test_unload_opt_out_still_cleans_nodes_before_removing_service_files(self):
        result = self.invoke(UNLOAD="0")
        self.assertEqual(result.returncode, 0, result)
        self.assertTrue((self.root / "sys/module/nvidia_rs").exists())
        self.assertFalse(self.calls("rmmod") + self.calls("tee"))
        self.assertTrue(all(not cap.exists() for cap in self.caps))
        self.assertLess(self.events.index(self.calls("helper")[0]), self.events.index(self.calls("rm")[0]))

    def test_manual_alias_inspection_or_unmount_error_stops_before_file_removal(self):
        self.remove_install_markers()
        shutil.rmtree(self.root / "sys/module/nvidia_rs")
        # The unmount failure must reach umount with a verified source inode.
        (self.root / "dev/nvidia-rs-rmapi-gpu0").hardlink_to(self.root / "dev/nvidia0")
        self.config["rdev"] = {"dev/nvidia0": "a:7d", "dev/nvidia-rs-rmapi-gpu0": "a:7d"}
        for error in ("mountpoint_error", "umount_error"):
            with self.subTest(error=error):
                self.config[error] = "nvidia0"
                result = self.invoke()
                self.config.pop(error)
                self.assert_recovery_preserved(result, markers=False, core=False)
                self.assertTrue((self.root / "dev/nvidia0").exists())
                self.assertFalse(self.calls("helper"))
                self.assertEqual(bool(self.calls("umount")), error == "umount_error")

    def test_manual_alias_cleanup_preserves_nonempty_files_and_links(self):
        self.remove_install_markers()
        shutil.rmtree(self.root / "sys/module/nvidia_rs")
        # No driver source remains. Only an unmounted placeholder can be removed.
        (self.root / "mounts.json").write_text("[]")
        owned = self.root / "dev/nvidia0"
        nonempty = self.root / "dev/nvidia1"
        nonempty.write_text("another owner\n")
        control = self.root / "dev/nvidiactl"
        control.unlink()
        control.symlink_to(self.sentinel)
        inode = control.lstat().st_ino
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result)
        self.assertFalse(owned.exists())
        self.assertEqual(nonempty.read_text(), "another owner\n")
        self.assertEqual(control.lstat().st_ino, inode)
        self.assertFalse(self.calls("helper"))
        self.assertTrue(all("--nofollow" in event["args"] for event in self.calls("mountpoint")))
        self.assert_unrelated_preserved()


if __name__ == "__main__":
    unittest.main()
