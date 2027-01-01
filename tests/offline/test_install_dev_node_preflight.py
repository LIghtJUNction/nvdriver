#!/usr/bin/env python3
"""Run install.sh with private paths and stubbed build/privileged commands.

No module, device, service, package, firmware download, or host configuration
operation reaches the host. NV_INSTALL_SCRIPT selects another installer revision.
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
    "NV_INSTALL_SCRIPT", str(Path(__file__).resolve().parents[2] / "install.sh"),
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

root = Path(os.environ["NV_INSTALL_FIXTURE_ROOT"]).resolve()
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
    path = Path(value)
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve()
    if not path.is_relative_to(root):
        raise RuntimeError("path outside installer fixture: " + str(path))
    return path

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
            if len(args) < 3 or inside(args[0]) != root / "tools/dev_reload_caps.py" or args[1:3] != ["lifecycle", "install"]:
                raise RuntimeError("unexpected lifecycle invocation")
            if config.get("remove_built_before_supervisor"):
                (root / "kernel-open/nvidia_rs.ko").unlink()
            os.execv(sys.executable, [sys.executable, *args])
        if name not in {"bash", "sh", "systemctl", "umount", "rmmod", "install", "depmod", "tee", "udevadm", "modprobe", "rm", "mkdir", "mv", "cp", "chmod"}:
            raise RuntimeError("unexpected privileged command: " + name)
    if name == "bash":
        if len(args) == 2 and inside(args[0]) == root / "install.sh" and args[1] == "--nv-rs-lifecycle-locked":
            os.execv(os.environ["NV_FIXTURE_REAL_BASH"], [os.environ["NV_FIXTURE_REAL_BASH"], *args])
        if not privileged or len(args) != 2 or args[0] != "tools/bind_dev_nodes.sh":
            raise RuntimeError("unexpected helper invocation")
        mode = args[1]
        record("helper", [mode])
        caps = root / "dev/nvidia-caps"
        if mode == "--check-recovery":
            if config.get("recovery_error"):
                print("fixture: reload recovery is pending", file=sys.stderr)
                return 9
            return 0
        if mode == "--check-layout":
            if caps.is_symlink() or (caps.exists() and not caps.is_dir()):
                print("ABORT: prepare a real capability directory before driver installation.", file=sys.stderr)
                return 9
            return 0
        if mode == "--bind":
            if caps.is_symlink() or config.get("late_bind_failure"):
                print("fixture device-node binding failure", file=sys.stderr)
                return 9
            (root / "nodes-bound").touch()
            return 0
        raise RuntimeError("unexpected helper mode: " + mode)
    if name == "sh":
        if not privileged or args != ["tools/dev_mode.sh", "migrate"]:
            raise RuntimeError("unexpected privileged shell invocation")
        record("dev-mode", ["migrate"])
        return 0

    record(name, args)
    if name == "uname" and args == ["-r"]:
        print("fixture-kernel")
    elif name == "make":
        if config.get("build_error"):
            return 7
        if args != ["modules"]:
            raise RuntimeError("unexpected build")
        (root / "kernel-open/nvidia_rs.ko").write_text("fixture build\n")
        (root / "kernel-open/nvidia_rs_dma_retention.ko").write_text("fixture build\n")
    elif name == "mokutil" and args == ["--sb-state"]:
        print("SecureBoot disabled")
    elif name == "lsmod":
        for path in sorted((root / "sys/module").iterdir()):
            if path.is_dir():
                print(path.name + " 1 0")
    elif name == "modinfo":
        if args == ["-n", "nvidia_rs"]:
            print(root / "lib/modules/fixture-kernel/updates/nvdriver/nvidia_rs.ko")
        elif args == ["-F", "srcversion", "kernel-open/nvidia_rs.ko"]:
            print("fixture-source")
        else:
            raise RuntimeError("unexpected modinfo arguments")
    elif name == "mountpoint":
        inside(args[-1])
        return 32
    elif name == "systemctl":
        service = root / "persistence-active"
        if args == ["is-active", "--quiet", "nvidia-persistenced"]:
            return 0 if service.exists() else 3
        if args == ["list-unit-files", "nvidia-cdi-refresh.service"]:
            return 1
        if args in (
            ["show", "-p", "LoadState", "--value", "nvidia-cdi-refresh.path"],
            ["show", "-p", "LoadState", "--value", "nvidia-cdi-refresh.service"],
        ):
            print("not-found")
            return 0
        if not privileged:
            raise RuntimeError("unexpected unprivileged systemctl mutation")
        if args == ["stop", "nvdriver-tune.service"]:
            return 0
        if args == ["stop", "nvidia-persistenced"]:
            service.unlink(missing_ok=True)
        elif args == ["start", "nvidia-persistenced"]:
            service.touch()
        elif args not in (["daemon-reload"], ["enable", "nvdriver-devnodes.service"], ["disable", "nvdriver-devnodes.service"]):
            raise RuntimeError("unexpected systemctl arguments")
    elif name == "rmmod" and privileged:
        if len(args) != 1 or args[0] != "nvidia_rs":
            raise RuntimeError("unexpected module removal")
        shutil.rmtree(root / "sys/module/nvidia_rs")
    elif name == "modprobe" and privileged:
        if not args or args[0] != "nvidia_rs":
            raise RuntimeError("unexpected module insertion")
        module = root / "sys/module/nvidia_rs"
        module.mkdir()
        version = "mismatched-source" if config.get("loaded_source_mismatch") else "fixture-source"
        (module / "srcversion").write_text(version + "\n")
    elif name == "install" and privileged:
        if args[:3] == ["-d", "-m", "0755"] and len(args) == 4:
            inside(args[3]).mkdir(parents=True, exist_ok=True)
        elif len(args) == 3 and args[0] in ("-Dm0755", "-Dm0644"):
            source, destination = inside(args[1]), inside(args[2])
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            destination.chmod(int(args[0][3:], 8))
        elif len(args) == 4 and args[0] == "-m":
            source, destination = inside(args[2]), inside(args[3])
            if destination.is_dir():
                destination /= source.name
            shutil.copyfile(source, destination)
            destination.chmod(int(args[1], 8))
        else:
            raise RuntimeError("unexpected install arguments")
    elif name == "tee" and privileged:
        if len(args) != 1:
            raise RuntimeError("unexpected tee arguments")
        target = inside(args[0])
        target.parent.mkdir(parents=True, exist_ok=True)
        data = sys.stdin.read()
        target.write_text(data)
        sys.stdout.write(data)
    elif name == "mkdir":
        parents = False
        targets = []
        for a in args:
            if a == "-p":
                parents = True
            elif a == "--" or a.startswith("-"):
                continue
            else:
                targets.append(inside(a))
        for target in targets:
            if parents:
                target.mkdir(parents=True, exist_ok=True)
            else:
                try:
                    target.mkdir()
                except FileExistsError:
                    return 1
    elif name == "mv":
        targets = [inside(a) for a in args if not a.startswith("-") and a != "--"]
        shutil.move(str(targets[0]), str(targets[1]))
    elif name == "cp":
        targets = [inside(a) for a in args if not a.startswith("-") and a != "--"]
        shutil.copy2(str(targets[0]), str(targets[1]))
    elif name == "chmod":
        pass
    elif name == "rm" and privileged:
        targets = [inside(a) for a in args if not a.startswith("-") and a != "--"]
        for target in targets:
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target, ignore_errors=True)
            else:
                target.unlink(missing_ok=True)
    elif name == "depmod" and privileged and args == ["-a", "fixture-kernel"]:
        pass
    elif name == "udevadm" and privileged and args == ["control", "--reload-rules"]:
        pass
    else:
        raise RuntimeError("unexpected fixture command: " + repr([name, *args]))
    return 0

try:
    sys.exit(run())
except Exception as error:
    record("fixture-refusal", [str(error)])
    print("fixture refusal: " + str(error), file=sys.stderr)
    sys.exit(97)
'''


class InstallDeviceNodePreflightTests(unittest.TestCase):
    def setUp(self):
        self.bash = shutil.which("bash")
        if self.bash is None:
            self.skipTest("Bash is required")
        folder = tempfile.TemporaryDirectory(prefix="nv-install-layout-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        for name in ("bin", "tools", "kernel-open", "dev", "sys/module/nvidia_rs",
                     "sys/bus/pci/devices", "proc", "etc/udev/rules.d", "lib", "usr/local/sbin", "var"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        (self.root / "sys/module/nvidia_rs/srcversion").write_text("original-source\n")
        (self.root / "persistence-active").touch()
        (self.root / "dev/nvidia-caps").mkdir()
        (self.root / "tools/bind_dev_nodes.sh").write_text("#!/bin/sh\n# Fixture helper; sudo dispatches its API.\n")
        for name in ("nvdriverctl", "dev_mode.sh", "dev_health.sh", "dev_reload.sh", "dev_reload_state.py"):
            (self.root / "tools" / name).write_text("# Installer-copy fixture; never executed.\n")
        # install.sh sources this helper when extraction is enabled. The fixture's
        # empty PCI tree keeps the real helper on the no-Ada path.
        ada_helper = Path(__file__).resolve().parents[2] / "tools/stage_ad102_firmware.sh"
        shutil.copyfile(ada_helper, self.root / "tools" / ada_helper.name)
        host_helper = Path(__file__).resolve().parents[2] / "tools/install_host_helpers.sh"
        helper_src = host_helper.read_text()
        for prefix in ("dev", "sys", "proc", "etc", "lib", "usr", "var", "run"):
            helper_src = helper_src.replace("/" + prefix + "/", str(self.root / prefix) + "/")
        (self.root / "tools" / host_helper.name).write_text(helper_src)
        packaging = self.root / "packaging/arch"
        packaging.mkdir(parents=True)
        (packaging / "62-nvdriver-dev.rules").write_text("# Fixture udev rule.\n")
        source = SOURCE.read_text()
        for prefix in ("dev", "sys", "proc", "etc", "lib", "usr", "var", "run"):
            source = source.replace("/" + prefix + "/", str(self.root / prefix) + "/")
        source = source.replace(" /dev ", f" {self.root / 'dev'} ")
        self.script = self.root / "install.sh"
        self.script.write_text(source)
        stub = self.root / "command_stub.py"
        stub.write_text("#!" + sys.executable + "\n" + COMMAND_STUB)
        stub.chmod(0o700)
        for name in ("sudo", "uname", "make", "mokutil", "lsmod", "modinfo", "mountpoint", "systemctl",
                     "bash", "sh", "umount", "rmmod", "install", "depmod", "tee", "udevadm", "modprobe", "rm", "mkdir", "mv", "cp", "chmod"):
            (self.root / "bin" / name).symlink_to(stub)
        # These read-only commands inspect only the relocated source/fixture.
        # No host sudo, install, mount, module or service executable is on PATH.
        for name in ("dirname", "readlink", "basename", "grep", "cat", "sed", "head", "ls", "tr", "mktemp", "flock", "test", "sha256sum", "cmp", "cut", "awk", "ln"):
            executable = shutil.which(name)
            if executable is None:
                self.skipTest("missing read utility: " + name)
            (self.root / "bin" / name).symlink_to(executable)
        (self.root / "bin/python3").symlink_to(sys.executable)
        (self.root / "run").mkdir(exist_ok=True)
        companion = CAPS_SOURCE.read_text()
        companion = companion.replace("OWNER_UID = 0", "OWNER_UID = " + str(os.geteuid()))
        companion = companion.replace('SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"',
                                      "SYSTEM_PATH = " + repr(str(self.root / "bin")))
        for prefix in ("run", "dev", "sys", "proc", "etc", "lib", "usr", "var"):
            companion = companion.replace("/" + prefix + "/", str(self.root / prefix) + "/")
        (self.root / "tools/dev_reload_caps.py").write_text(companion)
        self.config = {}

    def environment(self, **overrides):
        return {
            "PATH": str(self.root / "bin"), "LC_ALL": "C", "PYTHONNOUSERSITE": "1",
            "NV_FIXTURE_REAL_BASH": self.bash,
            "NV_INSTALL_FIXTURE_ROOT": str(self.root), "BUILD_BRIDGES": "0",
            "STANDALONE_DESKTOP": "0", "LOAD_DESKTOP_KMS": "0",
            "EXTRACT_FIRMWARE": "0", "SKIP_VOLTA_FOREVER": "1",
            "BIND_DEV_NODES": "1", **overrides,
        }

    def invoke(self, *, arguments=(), **overrides):
        (self.root / "config.json").write_text(json.dumps(self.config))
        environment = self.environment(**overrides)
        result = subprocess.run([self.bash, str(self.script), *arguments], cwd=self.root, env=environment,
                                text=True, capture_output=True, timeout=20)
        log = self.root / "commands.jsonl"
        self.events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        self.assertFalse([event for event in self.events if event["command"] == "fixture-refusal"],
                         (result, self.events))
        return result

    def host_mutations(self):
        return [event for event in self.events if event["command"] in {
            "rmmod", "modprobe", "install", "depmod", "tee", "udevadm", "umount", "dev-mode",
        } or (event["command"] == "systemctl" and event["args"][0] in {
            "stop", "start", "daemon-reload", "enable", "disable",
        })]

    def linked_caps(self):
        (self.root / "dev/nvidia-caps").rmdir()
        target = self.root / "external-caps"
        target.mkdir()
        marker = target / "unrelated-owner"
        marker.write_text("preserve this layout\n")
        (self.root / "dev/nvidia-caps").symlink_to(target)
        return marker

    def test_unsafe_layout_refuses_before_any_privileged_host_change(self):
        marker = self.linked_caps()
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(self.host_mutations(), [])
        self.assertIn("device-node layout is not ready", result.stderr)
        self.assertEqual([event["args"] for event in self.events if event["command"] == "helper"],
                         [["--check-recovery"], ["--check-layout"]])
        self.assertTrue((self.root / "persistence-active").exists())
        self.assertEqual((self.root / "sys/module/nvidia_rs/srcversion").read_text(), "original-source\n")
        self.assertFalse((self.root / "etc/modprobe.d/nvdriver.conf").exists())
        self.assertEqual(marker.read_text(), "preserve this layout\n")

    def test_safe_layout_is_checked_before_install_and_verification_runs(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result)
        check = {"command": "helper", "args": ["--check-layout"]}
        self.assertLess(self.events.index(check), self.events.index(self.host_mutations()[0]))
        self.assertIn("nvdriver installed and verified.", result.stdout)
        self.assertTrue((self.root / "persistence-active").exists())
        self.assertTrue((self.root / "nodes-bound").exists())
        unit = (self.root / "etc/systemd/system/nvdriver-devnodes.service").read_text()
        self.assertIn("nvdriver-bind-dev-nodes --bind", unit)
        self.assertIn("nvdriver-bind-dev-nodes --unbind", unit)
        for relative in ("etc/systemd/system/nvdriver-devnodes.service",
                         "etc/modprobe.d/nvdriver.conf", "etc/udev/rules.d/70-nvdriver.rules"):
            self.assertEqual((self.root / relative).stat().st_mode & 0o777, 0o644, relative)

    def test_late_bind_failure_still_verifies_and_restores_service(self):
        self.config["late_bind_failure"] = True
        result = self.invoke()
        self.assertEqual(result.returncode, 9, result)
        self.assertIn("== verify ==", result.stdout)
        self.assertIn("built srcversion: fixture-source, loaded: fixture-source", result.stdout)
        self.assertNotIn("nvdriver installed and verified.", result.stdout)
        self.assertIn("Installed files and host configuration remain in place", result.stderr)
        self.assertTrue((self.root / "persistence-active").exists())
        self.assertTrue((self.root / "etc/modprobe.d/nvdriver.conf").exists())
        bind = self.events.index({"command": "helper", "args": ["--bind"]})
        verify = self.events.index({"command": "modinfo", "args": ["-F", "srcversion", "kernel-open/nvidia_rs.ko"]})
        restart = self.events.index({"command": "systemctl", "args": ["start", "nvidia-persistenced"]})
        self.assertLess(bind, verify)
        self.assertLess(verify, restart)

    def test_binding_opt_out_skips_layout_and_bind(self):
        (self.root / "persistence-active").unlink(missing_ok=True)
        marker = self.linked_caps()
        result = self.invoke(BIND_DEV_NODES="0", CONFIGURE_MODPROBE="0")
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual([event["args"] for event in self.events if event["command"] == "helper"],
                         [["--check-recovery"]])
        self.assertEqual(marker.read_text(), "preserve this layout\n")

    def test_recovery_refusal_precedes_host_changes_with_either_binding_choice(self):
        self.config["recovery_error"] = True
        for binding in ("0", "1"):
            with self.subTest(binding=binding):
                (self.root / "commands.jsonl").unlink(missing_ok=True)
                result = self.invoke(BIND_DEV_NODES=binding)
                self.assertNotEqual(result.returncode, 0, result)
                self.assertIn("reload recovery checks failed", result.stderr)
                self.assertEqual(self.host_mutations(), [])
                self.assertEqual([event["args"] for event in self.events if event["command"] == "helper"],
                                 [["--check-recovery"]])
                self.assertTrue((self.root / "persistence-active").exists())
                self.assertEqual((self.root / "sys/module/nvidia_rs/srcversion").read_text(), "original-source\n")

    def test_busy_lifecycle_refuses_before_any_host_change_with_binding_opted_out(self):
        directory = self.root / "run/nvdriver-lifecycle"
        directory.mkdir(mode=0o700)
        lock = directory / "lock"
        lock.touch(mode=0o600)
        with lock.open("r+") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.invoke(BIND_DEV_NODES="0")
        self.assertNotEqual(result.returncode, 0, result)
        self.assertIn("another lifecycle or reload transaction", result.stderr)
        self.assertEqual(self.host_mutations(), [])
        self.assertFalse([event for event in self.events if event["command"] == "helper"])
        self.assertTrue((self.root / "persistence-active").exists())

    def test_internal_phase_flag_cannot_replace_the_inherited_lock(self):
        result = self.invoke(arguments=("--nv-rs-lifecycle-locked",),
                             NV_RS_LIFECYCLE_LOCK_FD="99")
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(self.host_mutations(), [])
        self.assertFalse([event for event in self.events if event["command"] in {"helper", "make"}])

    def test_build_failure_does_not_enter_the_host_phase(self):
        self.config["build_error"] = True
        result = self.invoke()
        self.assertEqual(result.returncode, 7, result)
        self.assertEqual(self.host_mutations(), [])
        self.assertFalse((self.root / "run/nvdriver-lifecycle").exists())
        self.assertTrue((self.root / "persistence-active").exists())

    def test_missing_build_after_privilege_handoff_leaves_running_driver_untouched(self):
        self.config["remove_built_before_supervisor"] = True
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertIn("missing or unreadable", result.stderr)
        self.assertEqual(self.host_mutations(), [])
        self.assertEqual((self.root / "sys/module/nvidia_rs/srcversion").read_text(), "original-source\n")
        self.assertTrue((self.root / "persistence-active").exists())

    def test_host_phase_applies_the_upstream_uvm_default_only_once(self):
        result = self.invoke(MODPROBE_ARGS="uvm_sysfs_compat=0 runtime_engines=0")
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual([event["args"] for event in self.events if event["command"] == "modprobe"],
                         [["nvidia_rs", "uvm_sysfs_compat=1", "uvm_sysfs_compat=0", "runtime_engines=0"]])

    def test_host_phase_preserves_explicit_install_settings(self):
        (self.root / "persistence-active").unlink(missing_ok=True)
        drv = self.root / "sys/bus/pci/drivers/nvidia_rs"
        drv.mkdir(parents=True, exist_ok=True)
        dev = self.root / "sys/bus/pci/devices/0000:02:00.0"
        dev.mkdir(parents=True, exist_ok=True)
        (dev / "driver").symlink_to(drv)
        result = self.invoke(BIND_DEV_NODES="0", CONFIGURE_MODPROBE="0", CONFIGURE_UDEV="0",
                             MODPROBE_ARGS="runtime_engines=0 pci_target=0000:02:00.0")
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual([event["args"] for event in self.events if event["command"] == "modprobe"],
                         [["nvidia_rs", "runtime_engines=0", "pci_target=0000:02:00.0"]])
        self.assertFalse((self.root / "etc/modprobe.d/nvdriver.conf").exists())
        self.assertFalse((self.root / "etc/udev/rules.d/70-nvdriver.rules").exists())
        self.assertEqual(sum(event["command"] == "make" for event in self.events), 1)

    def test_lifecycle_still_excludes_reload_after_module_files_are_installed(self):
        self.config["pause_before"] = "depmod"
        (self.root / "config.json").write_text(json.dumps(self.config))
        environment = self.environment(BIND_DEV_NODES="0")
        process = subprocess.Popen([self.bash, str(self.script)], cwd=self.root, env=environment,
                                   text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 8
            while not (self.root / "mutation-paused").exists():
                if process.poll() is not None or time.monotonic() >= deadline:
                    self.fail("installer did not reach the late mutation boundary")
                time.sleep(0.02)
            self.assertTrue((self.root / "lib/modules/fixture-kernel/updates/nvdriver/nvidia_rs.ko").exists())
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
        self.assertIn("nvdriver installed and verified.", stdout)

    def test_late_bind_and_verification_failure_still_restore_service(self):
        self.config.update(late_bind_failure=True, loaded_source_mismatch=True)
        result = self.invoke()
        self.assertEqual(result.returncode, 9, result)
        self.assertIn("== verify ==", result.stdout)
        self.assertIn("srcversion differs", result.stderr)
        self.assertIn("device-node binding is incomplete", result.stderr)
        self.assertNotIn("nvdriver installed and verified.", result.stdout)
        self.assertTrue((self.root / "persistence-active").exists())
        verify = self.events.index({"command": "modinfo", "args": ["-F", "srcversion", "kernel-open/nvidia_rs.ko"]})
        restart = self.events.index({"command": "systemctl", "args": ["start", "nvidia-persistenced"]})
        self.assertLess(verify, restart)


if __name__ == "__main__":
    unittest.main()
