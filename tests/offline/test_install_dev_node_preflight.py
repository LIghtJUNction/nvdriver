#!/usr/bin/env python3
"""Run install.sh with private paths and stubbed build/privileged commands.

No module, device, service, package, firmware download, or host configuration
operation reaches the host. NV_INSTALL_SCRIPT selects another installer revision.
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
    "NV_INSTALL_SCRIPT", str(Path(__file__).resolve().parents[2] / "install.sh"),
))

COMMAND_STUB = r'''
import json
import os
from pathlib import Path
import shutil
import sys

root = Path(os.environ["NV_INSTALL_FIXTURE_ROOT"]).resolve()
config = json.loads((root / "config.json").read_text())
name, args = Path(sys.argv[0]).name, sys.argv[1:]

def record(command, arguments):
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
    privileged = name == "sudo"
    if privileged:
        while args and args[0] in ("-n", "--"):
            args.pop(0)
        if not args:
            raise RuntimeError("empty sudo invocation")
        name, args = args[0], args[1:]
        if name not in {"bash", "sh", "systemctl", "umount", "rmmod", "install", "depmod", "tee", "udevadm", "modprobe"}:
            raise RuntimeError("unexpected privileged command: " + name)
    if name == "bash":
        if not privileged or len(args) != 2 or args[0] != "tools/bind_dev_nodes.sh":
            raise RuntimeError("unexpected helper invocation")
        mode = args[1]
        record("helper", [mode])
        caps = root / "dev/nvidia-caps"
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
        if args != ["modules"]:
            raise RuntimeError("unexpected build")
        (root / "kernel-open/nvidia_rs.ko").write_text("fixture build\n")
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
        if not privileged:
            raise RuntimeError("unexpected unprivileged systemctl mutation")
        if args == ["stop", "nvidia-persistenced"]:
            service.unlink(missing_ok=True)
        elif args == ["start", "nvidia-persistenced"]:
            service.touch()
        elif args not in (["daemon-reload"], ["enable", "nvdriver-devnodes.service"]):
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
                     "sys/bus/pci/devices", "proc", "etc", "lib", "usr/local/sbin", "var"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        (self.root / "sys/module/nvidia_rs/srcversion").write_text("original-source\n")
        (self.root / "persistence-active").touch()
        (self.root / "dev/nvidia-caps").mkdir()
        (self.root / "tools/bind_dev_nodes.sh").write_text("#!/bin/sh\n# Fixture helper; sudo dispatches its API.\n")
        for name in ("nvdriverctl", "dev_mode.sh", "dev_health.sh", "dev_reload.sh", "dev_reload_state.py"):
            (self.root / "tools" / name).write_text("# Installer-copy fixture; never executed.\n")
        packaging = self.root / "packaging/arch"
        packaging.mkdir(parents=True)
        (packaging / "62-nvdriver-dev.rules").write_text("# Fixture udev rule.\n")
        source = SOURCE.read_text()
        for prefix in ("dev", "sys", "proc", "etc", "lib", "usr", "var"):
            source = source.replace("/" + prefix + "/", str(self.root / prefix) + "/")
        self.script = self.root / "install.sh"
        self.script.write_text(source)
        stub = self.root / "command_stub.py"
        stub.write_text("#!" + sys.executable + "\n" + COMMAND_STUB)
        stub.chmod(0o700)
        for name in ("sudo", "uname", "make", "mokutil", "lsmod", "modinfo", "mountpoint", "systemctl"):
            (self.root / "bin" / name).symlink_to(stub)
        # These read-only commands inspect only the relocated source/fixture.
        # No host sudo, install, mount, module or service executable is on PATH.
        for name in ("dirname", "readlink", "basename", "grep", "cat", "sed", "head", "ls"):
            executable = shutil.which(name)
            if executable is None:
                self.skipTest("missing read utility: " + name)
            (self.root / "bin" / name).symlink_to(executable)
        self.config = {}

    def invoke(self, **overrides):
        (self.root / "config.json").write_text(json.dumps(self.config))
        environment = {
            "PATH": str(self.root / "bin"), "LC_ALL": "C", "PYTHONNOUSERSITE": "1",
            "NV_INSTALL_FIXTURE_ROOT": str(self.root), "BUILD_BRIDGES": "0",
            "STANDALONE_DESKTOP": "0", "LOAD_DESKTOP_KMS": "0",
            "EXTRACT_FIRMWARE": "0", "SKIP_VOLTA_FOREVER": "1",
            "BIND_DEV_NODES": "1", **overrides,
        }
        result = subprocess.run([self.bash, str(self.script)], cwd=self.root, env=environment,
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
            "stop", "start", "daemon-reload", "enable",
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
                         [["--check-layout"]])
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
        marker = self.linked_caps()
        result = self.invoke(BIND_DEV_NODES="0", CONFIGURE_MODPROBE="0")
        self.assertEqual(result.returncode, 0, result)
        self.assertFalse([event for event in self.events if event["command"] == "helper"])
        self.assertEqual(marker.read_text(), "preserve this layout\n")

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
