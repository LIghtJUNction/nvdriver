#!/usr/bin/env python3
"""Offline tests for development scripts and the GV100 firmware extractor."""
from __future__ import annotations

import hashlib
import importlib.util
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
import unittest
from unittest import mock
import zlib

REPO = Path(__file__).resolve().parents[2]
HANG_TIMEOUT = 60  # seconds; only ends a hung script
BIND_HOST_PATHS = re.compile(r"/run/\.containerenv|/\.dockerenv|/(?:dev|sys|proc)/")


def sandboxed_bind_script(root: Path) -> str:
    """tools/bind_dev_nodes.sh with its fixed host paths moved under the fixture root.

    The container markers move too, so --bind sees the fixture's markers rather than those of
    the host running the tests (a container CI runner would otherwise trip the namespace guard).
    One pass, so a fixture root whose own path holds one of these tokens is not rewritten again.
    """
    source = (REPO / "tools/bind_dev_nodes.sh").read_text()
    return BIND_HOST_PATHS.sub(lambda m: f"{root}{m.group(0)}", source)


STOCK_OBJ = Path("/usr/src/nvidia-580.178.04/nvidia/nv-kernel.o_binary")


class TestDevLoopScripts(unittest.TestCase):
    def test_shell_syntax_valid(self):
        for rel in ("tools/dev_mode.sh", "tools/dev_health.sh", "tools/dev_reload.sh"):
            proc = subprocess.run(["sh", "-n", str(REPO / rel)], check=False, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"{rel} syntax error: {proc.stderr}")

    def test_dev_mode_and_health_reject_bad_args(self):
        for cmd in (
            ["sh", str(REPO / "tools/dev_mode.sh"), "bogus"],
            ["sh", str(REPO / "tools/dev_mode.sh"), "status", "extra"],
            ["sh", str(REPO / "tools/dev_health.sh"), "bogus"],
            ["sh", str(REPO / "tools/dev_health.sh"), "pre", "extra"],
        ):
            proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 2, f"expected exit 2 for {cmd}, got {proc.returncode}")

    def test_dev_reload_rejects_malformed_and_missing_bdf(self):
        for bad_bdf in ("", "0000:01:00.0/../../x", "ZZZZ:01:00.0", "0000:ff:1f.7"):
            env = os.environ.copy()
            env["NV_RS_DEV_RELOAD_BDF"] = bad_bdf
            proc = subprocess.run(
                ["sh", str(REPO / "tools/dev_reload.sh")],
                check=False, env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 2, f"expected exit 2 for BDF={bad_bdf!r}")

    def test_dev_reload_forwards_live_uvm_sysfs_compat_value(self):
        # Reuse the current reload fixture so the real supervisor, journal and
        # privilege boundary run together with the module-parameter handling.
        spec = importlib.util.spec_from_file_location(
            "reload_gate_fixture", REPO / "tools/test_dev_reload_gate.py",
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for live, extra, expected in (
            ("N\n", (), "0"),
            ("0\n", (), "0"),
            ("Y\n", (), "1"),
            ("1\n", (), "1"),
            ("N\n", ("uvm_sysfs_compat=1",), "1"),
            ("Y\n", ("uvm_sysfs_compat=0",), "0"),
        ):
            with self.subTest(live=live, extra=extra):
                fixture = module.ReloadGateTests()
                fixture.setUp()
                try:
                    params = fixture.root / "sys/module/nvidia_rs/parameters"
                    (params / "uvm_sysfs_compat").write_text(live)
                    proc = subprocess.run(
                        ["sh", "tools/dev_reload.sh", "kernel-open/nvidia_rs.ko", *extra],
                        cwd=fixture.root, env=fixture.environment("success"),
                        capture_output=True, text=True, timeout=15,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                    self.assertEqual((params / "uvm_sysfs_compat").read_text().strip(), expected)
                    self.assertIn("insmod_nvidia_rs", fixture.events())
                finally:
                    fixture.doCleanups()

    def test_reload_rechecks_live_core_before_service_start(self):
        spec = importlib.util.spec_from_file_location(
            "reload_gate_fixture", REPO / "tools/test_dev_reload_gate.py",
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for state in ("coming", "going", ""):
            with self.subTest(state=state):
                fixture = module.ReloadGateTests()
                fixture.setUp()
                try:
                    health = fixture.root / "tools/dev_health.sh"
                    health.write_text(
                        '#!/bin/sh\n'
                        'if [ "$1" = pre ] && [ -f seen-pre ]; then\n'
                        f'    echo "{state}" > sys/module/nvidia_rs/initstate\n'
                        'fi\n'
                        '[ "$1" != pre ] || : > seen-pre\n'
                        'exec fixture-step health "$@"\n'
                    )
                    result, events = fixture.run_case("success", unload_only=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("nvidia_rs is not live", result.stderr)
                    self.assertIn("insmod_nvidia_rs", events)
                    self.assertNotIn("service_start", events)
                    self.assertTrue(fixture.journal.exists())
                finally:
                    fixture.doCleanups()

    def test_capture_run_library_path_survives_sudo(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tools = root / "tools/ioctl_capture"
            tools.mkdir(parents=True)
            for name in ("capture_stock.sh", "nv_ioctl_capture.c", "rm_alloc_param_sizes.h"):
                shutil.copyfile(REPO / "tools/ioctl_capture" / name, tools / name)
            fake_sudo = root / "fake-sudo"
            # Model sudo's environment filtering without gaining privileges.
            fake_sudo.write_text('#!/bin/sh\nunset LD_LIBRARY_PATH\nexec "$@"\n')
            fake_sudo.chmod(0o755)
            env = dict(os.environ, CAPTURE_SUDO=str(fake_sudo),
                       CAPTURE_TIMEOUT="10", LD_LIBRARY_PATH="/inherited")
            env.pop("LD_PRELOAD", None)
            env.pop("NV_CAPTURE_ALLOW_WORKLOAD_FAIL", None)
            env.pop("NV_CAPTURE_ROOT", None)
            env.pop("NV_CAPTURE_BUILD_DIR", None)
            explicit = str(root / "versioned libs") + ":/another"
            for value, sudo, expected, status in (
                (None, True, "", 0),
                ("", True, "", 0),
                (explicit, True, explicit, 0),
                (explicit, False, explicit, 0),
                (explicit, True, explicit, 7),
                (None, False, "/inherited", 0),
            ):
                with self.subTest(value=value, sudo=sudo, status=status):
                    run_env = env.copy()
                    run_env.pop("NV_CAPTURE_LIBRARY_PATH", None)
                    if value is not None:
                        run_env["NV_CAPTURE_LIBRARY_PATH"] = value
                    if not sudo:
                        run_env.pop("CAPTURE_SUDO")
                    proc = subprocess.run(
                        ["sh", str(tools / "capture_stock.sh"), "run", "library-path", "--",
                         "sh", "-c", 'printf "%s\\n%s\\n" "${LD_LIBRARY_PATH:-}" "$1"; exit "$2"',
                         "_", "argument with spaces", str(status)],
                        check=False, env=run_env, capture_output=True, text=True, timeout=20,
                    )
                    self.assertEqual(proc.returncode, status, proc.stdout + proc.stderr)
                    self.assertEqual((root / "captures/library-path.stdout").read_text(),
                                     expected + "\nargument with spaces\n")

    def test_capture_run_library_path_preserves_equals_in_executable(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tools = root / "tools/ioctl_capture"
            tools.mkdir(parents=True)
            for name in ("capture_stock.sh", "nv_ioctl_capture.c", "rm_alloc_param_sizes.h"):
                shutil.copyfile(REPO / "tools/ioctl_capture" / name, tools / name)
            fake_sudo = root / "fake-sudo"
            fake_sudo.write_text('#!/bin/sh\nunset LD_LIBRARY_PATH\nexec "$@"\n')
            fake_sudo.chmod(0o755)
            workload = root / "work=load"
            workload.write_text('#!/bin/sh\nprintf "%s\\n" "$LD_LIBRARY_PATH"\nprintf "<%s>\\n" "$@"\n')
            workload.chmod(0o755)
            explicit = str(root / "versioned libs")
            env = {"PATH": os.environ["PATH"], "LC_ALL": "C",
                   "CAPTURE_SUDO": str(fake_sudo), "CAPTURE_TIMEOUT": "10",
                   "NV_CAPTURE_LIBRARY_PATH": explicit}
            for args in ([], ["key=value", "argument with spaces"]):
                with self.subTest(args=args):
                    proc = subprocess.run(
                        ["sh", str(tools / "capture_stock.sh"), "run", "equals", "--",
                         str(workload), *args], check=False, env=env, capture_output=True, text=True,
                        timeout=20,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    expected = explicit + "\n" + ("".join(f"<{arg}>\n" for arg in args) or "<>\n")
                    self.assertEqual((root / "captures/equals.stdout").read_text(), expected)

    def test_capture_restore_finalizes_live_core_without_hiding_reload_failure(self):
        for reload_rc, state, trigger_rc, health_rc in (
            (0, "live", 0, 0), (3, "live", 0, 0), (3, "live", 9, 0),
            (0, "live", 9, 0), (2, None, 0, 0), (1, "live", 0, 0),
            (7, "live", 0, 0), (3, None, 0, 0), (3, "coming", 0, 0), (3, "going", 0, 0),
            (3, "live", 0, 1),
        ):
            with self.subTest(reload=reload_rc, state=state, trigger=trigger_rc, health=health_rc):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    (root / "tools/ioctl_capture").mkdir(parents=True)
                    (root / "bin").mkdir()
                    (root / "dev").mkdir()
                    (root / "dev/nvidia0").touch()
                    pci = root / "sys/bus/pci/devices/0000:01:00.0"
                    pci.mkdir(parents=True)
                    (pci / "vendor").write_text("0x10de\n")
                    (pci / "class").write_text("0x030000\n")
                    (root / "kernel-open").mkdir()
                    (root / "kernel-open/nvidia_rs.ko").touch()
                    if state is not None:
                        (root / "sys/module/nvidia").mkdir(parents=True)
                        module = root / "sys/module/nvidia_rs"
                        module.mkdir(parents=True)
                        (module / "initstate").write_text("live\n")
                    source = (REPO / "tools/ioctl_capture/capture_stock.sh").read_text()
                    for name in ("sys", "proc", "dev"):
                        source = source.replace(f"/{name}/", f"{root}/{name}/")
                    script = root / "tools/ioctl_capture/capture_stock.sh"
                    script.write_text(source)
                    reload = f"exit {reload_rc}\n"
                    if state is not None:
                        # Model state after the fake reload, not before preflight.
                        reload = f'printf "%s\\n" {state} > sys/module/nvidia_rs/initstate\n' + reload
                    (root / "tools/dev_reload.sh").write_text(reload)
                    (root / "tools/dev_health.sh").write_text(
                        f'printf "health:%s\\n" "$1"\nexit {health_rc}\n')
                    for name, body in {
                        "sync": "exit 0\n",
                        "modinfo": 'echo "experimental_r620_ada:fixture parameter"\n',
                        "sudo": 'case "$1" in\n'
                        'udevadm) printf "misc-replay\\n"; exit "$TRIGGER_STATUS" ;;\n'
                        'sh) printf "prepare-memory\\n"; exit 0 ;;\n'
                        'rm|rmmod) echo "cleanup:$*" ;;\n'
                        '*) exit 97 ;;\nesac\n',
                    }.items():
                        path = root / "bin" / name
                        path.write_text("#!/bin/sh\n" + body)
                        path.chmod(0o755)
                    env = dict(os.environ, PATH=f"{root / 'bin'}:{os.defpath}",
                               NV_RS_DEV_RELOAD_BDF="0000:01:00.0",
                               TRIGGER_STATUS=str(trigger_rc))
                    proc = subprocess.run(["sh", str(script), "restore"], check=False, env=env,
                                          capture_output=True, text=True, timeout=HANG_TIMEOUT)
                    self.assertEqual(proc.returncode, reload_rc or trigger_rc, proc.stderr)
                    self.assertIn("prepare-memory", proc.stdout)
                    if state is None:
                        self.assertIn("cleanup:rm", proc.stdout)
                        self.assertIn(str(root / "dev/nvidia0"), proc.stdout)
                    else:
                        self.assertNotIn("cleanup:", proc.stdout)
                    self.assertEqual("misc-replay" in proc.stdout,
                                     reload_rc == 0 or (reload_rc == 3 and state == "live" and health_rc == 0))
                    self.assertEqual("health:pre" in proc.stdout, reload_rc == 3 and state == "live")
                    self.assertNotIn("health:post", proc.stdout)


class TestBindDevNodesArguments(unittest.TestCase):
    def run_script(self, args, uvm_entry=None, node_names=(), unbind_success=False,
                   foreign_mount_ns=False, extra_env=None, container_marker=False):
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("bash not available")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ("dev", "sys", "proc", "bin"):
                (root / name).mkdir()
            modules = root / "sys/module"
            (modules / "nvidia_rs").mkdir(parents=True)
            if uvm_entry == "stock":
                (modules / "nvidia_uvm").mkdir()
            elif uvm_entry:
                (modules / uvm_entry).mkdir(exist_ok=True)
                (modules / "nvidia_uvm").symlink_to(uvm_entry)
            for module in modules.iterdir():
                if module.is_dir():
                    (module / "initstate").write_text("live\n")
            provider = "240 nvidia-uvm\n" if uvm_entry in ("stock", "other_module") else ""
            (root / "proc/devices").write_text("Character devices:\n" + provider + "Block devices:\n")
            # Redirect fixed device paths and trap commands so regressions cannot
            # touch host devices. The stub makes an accidental --unbind observable.
            source = sandboxed_bind_script(root)
            script = root / "bind_dev_nodes.sh"
            script.write_text(source)
            for name in ("nvidiactl", *node_names):
                (root / "dev" / name).touch()
            if container_marker:
                (root / ".dockerenv").touch()
            if foreign_mount_ns:
                for pid in ("1", "self"):
                    (root / "proc" / pid / "ns").mkdir(parents=True)
                    (root / "proc" / pid / "ns" / "mnt").touch()
            log = root / "commands.log"
            for name in ("mountpoint", "mount", "umount", "mknod", "chmod", "chown", "rm", "rmdir",
                         "mkdir", "touch", "stat", "grep"):
                command = root / "bin" / name
                command.write_text(
                    '#!/bin/sh\n'
                    'printf "%s\\n" "${0##*/} $*" >> "$NODE_COMMAND_LOG"\n'
                    'exit 97\n'
                )
                command.chmod(0o755)
            # Module-state and registration inspection is read-only; all
            # mutation commands above still fail if unexpectedly reached.
            for name in ("cat", "awk"):
                command = shutil.which(name)
                self.assertIsNotNone(command)
                (root / "bin" / name).symlink_to(command)
            env = os.environ.copy()
            env.pop("NV_RS_BIND_ALLOW_NONHOST_NS", None)
            env.update(PATH=str(root / "bin"), NODE_COMMAND_LOG=str(log))
            env.update(extra_env or {})
            proc = subprocess.run(
                [bash, str(script), *args],
                check=False, env=env, capture_output=True, text=True, timeout=HANG_TIMEOUT,
            )
            return proc, log.read_text() if log.exists() else ""

    def test_rejects_invalid_arguments_before_device_operations(self):
        for args in (
            ["--bind", "extra"], ["--unbind", "--help"], ["--unbind", "extra"],
            ["--help", "extra"], ["-h", "extra"], ["--bogus"], [""],
            ["--only", "nvidia0"], ["--bind", "--only"], ["--bind", "--only", ""],
            ["--bind", "--only", "../nvidia0"], ["--bind", "--only", "nvidia00"],
            ["--bind", "--only", "nvidia0", "nvidia0"],
            ["--unbind", "--only", "nvidiactl", "--help"],
            ["--reconcile-caps", "extra"], ["--reconcile-caps", "--only", "nvidia0"],
            ["--bind", "--only", "--reconcile-caps"], ["--list-bound", "--only"],
        ):
            with self.subTest(args=args):
                proc, calls = self.run_script(args)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("Usage:", proc.stderr)
                self.assertEqual(calls, "")

    def test_help_exits_before_device_checks(self):
        for args in (["--help"], ["-h"]):
            with self.subTest(args=args):
                proc, calls = self.run_script(args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("Usage:", proc.stdout)
                self.assertEqual(proc.stderr, "")
                self.assertEqual(calls, "")

    def test_default_mode_remains_bind(self):
        for args in ([], ["--bind"]):
            with self.subTest(args=args):
                proc, calls = self.run_script(args)
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("nvidia-rs-rmapi-ctl not found", proc.stderr)
                self.assertEqual(calls, "")

    def test_bind_refuses_a_foreign_mount_namespace(self):
        proc, calls = self.run_script(["--bind"], foreign_mount_ns=True)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("not in the host mount namespace", proc.stderr)
        self.assertEqual(calls, "")
        proc, _ = self.run_script(["--bind"], foreign_mount_ns=True,
                                  extra_env={"NV_RS_BIND_ALLOW_NONHOST_NS": "1"})
        self.assertNotIn("not in the host mount namespace", proc.stderr)

    def test_bind_refuses_a_container_marker(self):
        proc, calls = self.run_script(["--bind"], container_marker=True)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("not in the host mount namespace", proc.stderr)
        self.assertEqual(calls, "")

    def test_builtin_uvm_sysfs_alias_allows_binding(self):
        proc, calls = self.run_script(["--bind"], uvm_entry="nvidia_rs")
        self.assertIn("nvidia-rs-rmapi-ctl not found", proc.stderr)
        self.assertEqual(calls, "")

    def test_stock_or_foreign_uvm_entry_blocks_binding(self):
        for entry in ("stock", "other_module"):
            with self.subTest(entry=entry):
                proc, calls = self.run_script(["--bind"], uvm_entry=entry)
                self.assertIn("stock NVIDIA", proc.stderr)
                self.assertEqual(calls, "")



class TestSelectedDeviceAliases(unittest.TestCase):
    def exercise(self, args, mounted=(), missing=(), foreign=(), caps=False,
                 symlink_sources=(), mount_error=0, unmount_error=False, vanish_after_ctl=False,
                 stale=None, stale_fs="0:5"):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ("dev", "sys", "proc", "bin"):
                (root / name).mkdir()
            (root / "proc/devices").write_text("Character devices:\n246 nvidia-caps\n" if caps else "")
            sources = {"nvidiactl": "nvidia-rs-rmapi-ctl", "nvidia12": "nvidia-rs-rmapi-gpu12",
                       "nvidia-uvm": "nvidia-rs-uvm", "nvidia-modeset": "nvidia-rs-modeset"}
            for alias, src in sources.items():
                if alias not in missing:
                    (root / "dev" / src).write_text("source")
                dest = root / "dev" / alias
                if alias in mounted and alias not in foreign and alias not in (stale or {}):
                    dest.hardlink_to(root / "dev" / src)
                else:
                    dest.write_text("unrelated")
                if alias in symlink_sources:
                    source_path = root / "dev" / src
                    actual = source_path.with_name(src + ".real")
                    source_path.rename(actual)
                    source_path.symlink_to(actual.name)
            (root / "dev/nvidia0-backup").write_text("unrelated")
            if stale is not None:
                lines = [f"22 1 0:5 / {root}/dev rw - devtmpfs udev rw"]
                records = [(alias, mount_root) for alias, roots in stale.items()
                           for mount_root in ((roots,) if isinstance(roots, str) else roots)]
                for mount_id, (alias, mount_root) in enumerate(records, 30):
                    lines.append(f"{mount_id} 22 {stale_fs} {mount_root} {root}/dev/{alias} "
                                 "rw - devtmpfs udev rw")
                (root / "proc/self").mkdir()
                (root / "proc/self/mountinfo").write_text("\n".join(lines) + "\n")
            source = sandboxed_bind_script(root)
            # Regular files stand in for devices; actual inode comparisons remain unchanged.
            source = source.replace(" -c ", " -f ")
            script = root / "bind.sh"
            script.write_text(source)
            for name in ("mountpoint", "mount", "umount", "mknod", "chmod"):
                command = root / "bin" / name
                command.write_text(
                    "#!/bin/sh\n"
                    'printf "%s\\n" "${0##*/} $*" >> "$TEST_ROOT/calls"\n'
                    'if [ "${0##*/}" = mountpoint ]; then\n'
                    '  [ "$TEST_MOUNT_ERROR" -eq 0 ] || exit "$TEST_MOUNT_ERROR"\n'
                    '  for path do :; done\n'
                    '  case " $TEST_MOUNTS " in *" ${path##*/} "*) exit 0;; *) exit 32;; esac\n'
                    'fi\n'
                    'if [ "${0##*/}" = umount ] && [ "$TEST_UNMOUNT_ERROR" = 1 ]; then exit 1; fi\n'
                    'if [ "$TEST_VANISH" = 1 ] && [ "$0" = "$TEST_ROOT/bin/mount" ]; then\n'
                    '  case "$*" in */dev/nvidiactl) rm -f "$TEST_ROOT/dev/nvidia-rs-rmapi-gpu12" "$TEST_ROOT/dev/nvidia-rs-modeset";; esac\n'
                    'fi\n'
                )
                command.chmod(0o755)
            env = dict(os.environ, PATH=f"{root}/bin:{os.defpath}", TEST_ROOT=td,
                       TEST_MOUNTS=" ".join(mounted), TEST_MOUNT_ERROR=str(mount_error),
                       TEST_UNMOUNT_ERROR=str(int(unmount_error)), TEST_VANISH=str(int(vanish_after_ctl)))
            proc = subprocess.run(["bash", str(script), *args], check=False, env=env,
                                  capture_output=True, text=True, timeout=HANG_TIMEOUT)
            log = root / "calls"
            return proc, log.read_text().splitlines() if log.exists() else []

    def test_snapshot_ignores_unmounted_and_noncanonical_names(self):
        proc, calls = self.exercise(["--list-bound"], mounted=("nvidia12", "nvidia-modeset", "nvidia0-backup"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(set(proc.stdout.split()), {"nvidia12", "nvidia-modeset"})
        self.assertTrue(all(line.startswith("mountpoint ") for line in calls))

    def test_snapshot_refuses_foreign_mount_before_mutation(self):
        proc, calls = self.exercise(["--list-bound"], mounted=("nvidia12",), foreign=("nvidia12",))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("does not match its current driver source", proc.stderr)
        self.assertTrue(all(line.startswith("mountpoint ") for line in calls))

    def test_snapshot_refuses_symlinked_source_even_with_matching_inode(self):
        proc, calls = self.exercise(["--list-bound"], mounted=("nvidia12",), symlink_sources=("nvidia12",))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("refusing unrelated mount", proc.stderr)
        self.assertTrue(all(line.startswith("mountpoint ") for line in calls))

    def test_snapshot_lists_alias_whose_own_source_was_deleted(self):
        for missing in (("nvidia-uvm",), ()):
            with self.subTest(missing=missing):
                proc, calls = self.exercise(["--list-bound"], mounted=("nvidia-uvm",),
                                            missing=missing,
                                            stale={"nvidia-uvm": "/nvidia-rs-uvm//deleted"})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.split(), ["nvidia-uvm"])
                self.assertTrue(all(line.startswith("mountpoint ") for line in calls))

    def test_snapshot_refuses_other_deleted_or_overmounted_sources(self):
        deleted = "/nvidia-rs-uvm//deleted"
        for roots, fs in (("/nvidia-rs-rmapi-gpu12//deleted", "0:5"),
                          ("/nvidia-uvm//deleted", "0:5"),
                          ("/nvidia-rs-uvm", "0:5"), (deleted, "0:99"),
                          ((deleted, "/nvidia-uvm"), "0:5"),
                          (("/nvidia-uvm", deleted), "0:5"),
                          ((deleted, deleted), "0:5")):
            with self.subTest(roots=roots, fs=fs):
                proc, calls = self.exercise(["--list-bound"], mounted=("nvidia-uvm",),
                                            stale={"nvidia-uvm": roots}, stale_fs=fs)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout, "")
                self.assertTrue(all(line.startswith("mountpoint ") for line in calls))

    def test_snapshot_refuses_stale_alias_with_symlinked_source(self):
        proc, calls = self.exercise(["--list-bound"], mounted=("nvidia-uvm",),
                                    symlink_sources=("nvidia-uvm",),
                                    stale={"nvidia-uvm": "/nvidia-rs-uvm//deleted"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertTrue(all(line.startswith("mountpoint ") for line in calls))

    def test_snapshot_reports_mountpoint_errors_without_mutation(self):
        for status in (1, 126):
            with self.subTest(status=status):
                proc, calls = self.exercise(["--list-bound"], mount_error=status)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(f"(exit {status})", proc.stderr)
                self.assertTrue(all(line.startswith("mountpoint ") for line in calls))

    def test_selective_unbind_stops_at_first_failure(self):
        proc, calls = self.exercise(["--unbind", "--only", "nvidiactl", "nvidia-uvm"],
                                    mounted=("nvidiactl", "nvidia-uvm"), unmount_error=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(any(line.startswith("umount ") and line.endswith("/dev/nvidiactl") for line in calls))
        self.assertNotIn("/dev/nvidia-uvm", "\n".join(calls))

    def test_selected_source_disappearing_after_preflight_is_failure(self):
        for alias in ("nvidia12", "nvidia-modeset"):
            with self.subTest(alias=alias):
                proc, calls = self.exercise(["--bind", "--only", "nvidiactl", alias],
                                            vanish_after_ctl=True)
                self.assertNotEqual(proc.returncode, 0, calls)
                self.assertTrue(any(line.startswith("mount --bind ") and
                                    line.endswith("/dev/nvidiactl") for line in calls), calls)
                self.assertFalse(any(line.startswith("mount --bind ") and
                                     line.endswith("/dev/" + alias) for line in calls), calls)


class TestExtractGv100Firmware(unittest.TestCase):
    def test_all_rejects_conflicting_pack_and_manifest_paths_before_writing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for out, manifest in (("gp104-runtime.fw", "gv100.json"),
                                  ("custom.fw", "gp100.fw"), ("custom.fw", "custom.fw")):
                with self.subTest(out=out, manifest=manifest):
                    pack = root / out
                    pack.write_bytes(b"existing pack")
                    proc = subprocess.run(
                        [sys.executable, str(REPO / "tools/extract_gv100_firmware.py"),
                         "--family", "all", "--out", str(pack), "--manifest", str(root / manifest),
                         "--rm-object", str(root / "missing-object")],
                        check=False, capture_output=True, text=True,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("output path conflict", proc.stderr)
                    self.assertEqual(pack.read_bytes(), b"existing pack")
                    self.assertEqual(list(root.iterdir()), [pack])
                    pack.unlink()

    def test_all_rejects_implied_output_alias_of_rm_source(self):
        for alias in ("direct", "symlink", "hardlink", "directory-symlink"):
            with self.subTest(alias=alias), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                implied = root / "gp104-runtime.fw"
                source = implied if alias == "direct" else root / "rm-object"
                source.write_bytes(b"source")
                if alias == "symlink":
                    implied.symlink_to(source)
                if alias == "hardlink":
                    implied.hardlink_to(source)
                if alias == "directory-symlink":
                    directory = root / "inputs"
                    directory.mkdir()
                    implied.symlink_to(directory, target_is_directory=True)
                    (directory / "rm").symlink_to(source)
                    source = implied / "rm"
                before = set(root.iterdir())
                proc = subprocess.run(
                    [sys.executable, str(REPO / "tools/extract_gv100_firmware.py"),
                     "--family", "all", "--out", str(root / "gv100.fw"),
                     "--manifest", str(root / "manifest.json"), "--rm-object", str(source)],
                    check=False, capture_output=True, text=True,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("output path conflict", proc.stderr)
                self.assertEqual(set(root.iterdir()), before)
                self.assertEqual(source.read_bytes(), b"source")

    def test_atomic_write_sets_readable_mode_and_preserves_existing_metadata(self):
        spec = importlib.util.spec_from_file_location(
            "extract_gv100_firmware", REPO / "tools/extract_gv100_firmware.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "manifest.json"
            mod._atomic_write_bytes(p, b"first\n")
            self.assertEqual(p.read_bytes(), b"first\n")
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o644)

            p.chmod(0o640)
            st_before = p.stat()
            with mock.patch.object(mod.os, "chown", wraps=mod.os.chown) as chown_mock:
                mod._atomic_write_bytes(p, b"second\n")
            self.assertEqual(p.read_bytes(), b"second\n")
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o640)
            chown_mock.assert_called_once()
            self.assertEqual(chown_mock.call_args.args[1:], (st_before.st_uid, st_before.st_gid))

    def test_missing_rm_object_gives_clean_error(self):
        proc = subprocess.run(
            [sys.executable, str(REPO / "tools/extract_gv100_firmware.py"),
             "--rm-object", "/nonexistent/nv-kernel.o_binary"],
            check=False, capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("kernel object not found", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_gp100_pack_carries_the_records_of_the_protected_image(self):
        spec = importlib.util.spec_from_file_location(
            "extract_gv100_firmware", REPO / "tools/extract_gv100_firmware.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # A made-up object: every descriptor stores its own address, uncompressed.
        base = 0x1140000
        data = bytearray(0x30000)
        pointers = {}

        def descriptor(address):
            struct.pack_into("<IIQI", data, address - base, 4, 4, 0, 2)
            struct.pack_into("<I", data, address - base + 0x18000, address)
            pointers[address + 8] = address + 0x18000
            return address

        # Two GM20x bundles share a descriptor; the second retains its own record.
        entries = {0x11432e0: ((0x12, 0x114fb00), (0x23, 0x114fb18)),
                   0x11432b8: ((0x23, 0x1157000), (0x18, 0x1157030)),
                   0x1143200: ((0x23, 0x1157000), (0x18, 0x1157018)),
                   0x1143290: ((0x23, 0x1157048), (0x18, 0x1157060)),
                   0x1143150: ((0x23, 0x1157078), (0x18, 0x1157090)),
                   0x1143740: ((0x12, 0x114f6b0), (0x23, 0x114f6c8))}
        bundles = {*mod.BUNDLES, *mod.LATER_BUNDLES, *mod.MINION_BUNDLES,
                   *(bundle for family in mod.LEGACY_FAMILY_BUNDLES.values() for bundle in family)}
        for number, bundle in enumerate(sorted(bundles)):
            tagged = entries.get(bundle, ((0x23, 0x1156000 + 0x18 * number),))
            struct.pack_into("<I", data, bundle - base, len(tagged))
            for index, (tag, address) in enumerate(tagged):
                struct.pack_into("<I", data, bundle - base + 8 + 16 * index, tag)
                pointers[bundle + 16 + 16 * index] = descriptor(address)
        for address in (*mod.DIRECT, *mod.LATER_DIRECT, *mod.UNLOAD_DIRECT, *mod.MSENC_DIRECT,
                        *mod.GP104_WPR_DESCRIPTORS, *mod.GP104_NVENC_DESCRIPTORS,
                        *mod.GP100_WPR_DESCRIPTORS, *mod.GM107_GR_DESCRIPTORS):
            descriptor(address)

        def table(path):
            blob = path.read_bytes()
            count, = struct.unpack_from("<I", blob, 12)
            rows = [struct.unpack_from("<8I", blob, 48 + 64 * index) for index in range(count)]
            for address, _, _, _, stored, _, offset, _ in rows:
                self.assertEqual(blob[offset:offset + stored], address.to_bytes(4, "little"))
            return [(address, bundle) for address, bundle, *_ in rows]

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "nv-kernel.o_binary"
            source.write_bytes(b"made-up object")
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            arguments = ["--rm-object", str(source), "--family", "all",
                         "--out", str(root / "gv100.fw"), "--manifest", str(root / "gv100.json")]
            with mock.patch.object(mod, "DIGEST", digest), \
                    mock.patch.object(mod, "_parse_elf_regions",
                                      return_value=({0: (base, bytes(data))}, pointers)), \
                    mock.patch("builtins.print"):
                self.assertEqual(mod.main(arguments), 0)
                for family in ("gm20x", "gp100", "gp10x"):
                    with self.subTest(family=family):
                        mod.verify_pack(root / f"{family}.fw", family)
                gp100 = table(root / "gp100.fw")
                gp104 = table(root / "gp104-runtime.fw")
                gp10x = table(root / "gp10x.fw")

                # A file of the older extractor is stale.
                self.assertEqual(mod.main([*arguments, "--check"]), 0)
                with mock.patch.dict(mod.FAMILY_DESCRIPTORS, {"gp100": ()}):
                    self.assertEqual(mod.main([*arguments, "--family", "gp100"]), 0)
                self.assertEqual(table(root / "gp100.fw"), gp100[:len(gp100) - 14])
                with self.assertRaisesRegex(SystemExit, "gp100.fw .* stale"):
                    mod.main([*arguments, "--family", "gp100", "--check"])

        # The PMU image and layout stay the tagged records of their bundle, once.
        tagged = [address for address, bundle in gp100 if bundle]
        direct = [address for address, bundle in gp100 if not bundle]
        self.assertEqual(tagged[-2:], [0x114f6b0, 0x114f6c8])
        self.assertEqual(direct, [address for address in mod.GP100_WPR_DESCRIPTORS
                                  if address not in (0x114f6b0, 0x114f6c8)])
        self.assertEqual(len(mod.GP100_WPR_DESCRIPTORS), 16)
        self.assertEqual(len({address for address, _ in gp100}), len(gp100))
        self.assertEqual([address for address, bundle in gp104 if not bundle],
                         list(mod.GP104_WPR_DESCRIPTORS + mod.GP104_NVENC_DESCRIPTORS))
        self.assertEqual(mod.GP104_NVENC_DESCRIPTORS, (0x114aca0, 0x114add8))
        self.assertTrue(all(bundle for _, bundle in gp10x))

    def test_legacy_family_check_mode_does_not_write_and_detects_staleness(self):
        if not STOCK_OBJ.is_file():
            self.skipTest("580.178.04 nv-kernel.o_binary not present on host")
        with tempfile.TemporaryDirectory() as td:
            out_gv = Path(td) / "gv100.fw"
            out_gm = Path(td) / "gm20x.fw"
            manifest = Path(td) / "gv100.json"

            # --check on missing gm20x.fw must fail and NOT create gm20x.fw
            proc = subprocess.run(
                [sys.executable, str(REPO / "tools/extract_gv100_firmware.py"),
                 "--rm-object", str(STOCK_OBJ), "--family", "gm20x",
                 "--out", str(out_gv), "--manifest", str(manifest), "--check"],
                check=False, capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(out_gm.exists(), "--check must never write gm20x.fw")

            # Extract gm20x.fw, then --check must pass
            proc = subprocess.run(
                [sys.executable, str(REPO / "tools/extract_gv100_firmware.py"),
                 "--rm-object", str(STOCK_OBJ), "--family", "gm20x",
                 "--out", str(out_gv), "--manifest", str(manifest)],
                check=False, capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(out_gm.is_file())

            proc = subprocess.run(
                [sys.executable, str(REPO / "tools/extract_gv100_firmware.py"),
                 "--rm-object", str(STOCK_OBJ), "--family", "gm20x",
                 "--out", str(out_gv), "--manifest", str(manifest), "--check"],
                check=False, capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

            # Corrupt one byte -> --check must fail
            data = bytearray(out_gm.read_bytes())
            data[-1] ^= 0xff
            out_gm.write_bytes(bytes(data))
            proc = subprocess.run(
                [sys.executable, str(REPO / "tools/extract_gv100_firmware.py"),
                 "--rm-object", str(STOCK_OBJ), "--family", "gm20x",
                 "--out", str(out_gv), "--manifest", str(manifest), "--check"],
                check=False, capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)

    def test_verify_pack_checks_family_requirements_and_digests_without_rm_object(self):
        spec = importlib.util.spec_from_file_location(
            "extract_gv100_firmware", REPO / "tools/extract_gv100_firmware.py"
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        import zlib

        def raw_deflate(data: bytes, level: int = zlib.Z_DEFAULT_COMPRESSION) -> bytes:
            comp = zlib.compressobj(level=level, wbits=-15)
            return comp.compress(data) + comp.flush()

        expected_gp104_nvdec_hs = (
            (0x23, 0x114b318, 3584, 0xb),
            (0x18, 0x114b330, 36, 0xb),
            (0x31, 0x114b348, 4, 0xa),
            (0x32, 0x114b360, 4, 0xa),
            (0x0d, 0x114b378, 16, 0xa),
            (0x0e, 0x114b390, 16, 0xa),
        )
        self.assertEqual(mod.GP104_NVDEC_HS_ENTRIES, expected_gp104_nvdec_hs)
        gp104_nvdec_specs = {
            tag: (desc, size, flags) for tag, desc, size, flags in expected_gp104_nvdec_hs
        }

        def make_recs(bundles, directs, required_tags=()):
            recs = []
            next_desc = 0x1000
            tags_by_bundle = {}
            for b, t in required_tags:
                tags_by_bundle.setdefault(b, []).append(t)
            for b in sorted(bundles):
                for tag in tags_by_bundle.get(b, (1,)):
                    if b == mod.GP104_NVDEC_HS_BUNDLE and tag in gp104_nvdec_specs:
                        desc, decoded_size, flags = gp104_nvdec_specs[tag]
                        raw = b"\x00" * decoded_size
                        stored = raw_deflate(raw) if (flags & 1) else raw
                    else:
                        desc, decoded_size, flags, stored = next_desc, 4, 0, b"abcd"
                        next_desc += 1
                    recs.append({
                        "descriptor": desc,
                        "bundle": b,
                        "tag": tag,
                        "decoded_size": decoded_size,
                        "stored_bytes": len(stored),
                        "flags": flags,
                        "stored": stored,
                    })
            for d in directs:
                recs.append({
                    "descriptor": d,
                    "bundle": 0,
                    "tag": 0,
                    "decoded_size": 4,
                    "stored_bytes": 4,
                    "flags": 0,
                    "stored": b"efgh",
                })
            return recs

        script = str(REPO / "tools/extract_gv100_firmware.py")

        def run_verify(target_pack, family, *extra):
            return subprocess.run(
                [sys.executable, script, "--verify-pack", str(target_pack), "--family", family, *extra],
                check=False, capture_output=True,
                text=True,
            )

        with tempfile.TemporaryDirectory() as td:
            pack = Path(td) / "gp104-runtime.fw"
            bundles, directs, req_tags = mod._expected_family_spec("gp104-runtime")
            valid_recs = make_recs(bundles, directs, req_tags)
            valid_blob = mod.pack_container(valid_recs)
            pack.write_bytes(valid_blob)
            proc = run_verify(pack, "gp104-runtime")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("does not authenticate", proc.stderr)

            # The stored checksum is not a trusted signature: a forged checksum must never pass silently.
            tampered = bytearray(valid_blob)
            size, offset = struct.unpack_from("<I4xI", tampered, 48 + 16)
            tampered[offset] ^= 1
            tampered[80:112] = hashlib.sha256(tampered[offset:offset + size]).digest()
            pack.write_bytes(tampered)
            proc = run_verify(pack, "gp104-runtime")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("does not authenticate", proc.stderr)

            def raw_deflate(data: bytes, level: int = zlib.Z_DEFAULT_COMPRESSION) -> bytes:
                comp = zlib.compressobj(level=level, wbits=-15)
                return comp.compress(data) + comp.flush()

            # Compressed record (flags & 1 != 0, including stock metadata bits like 0xb)
            # must inflate to exactly decoded_size bytes; trailing bytes are ignored.
            deflated_16 = raw_deflate(b"0123456789abcdef")
            deflated_130k = raw_deflate(b"\x00" * 131072)
            deflated_192k_stored = raw_deflate(bytes(range(256)) * 768, level=0)
            for label, payload, decoded_sz in (
                ("small_with_trailing", deflated_16 + b"\x00\x00", 16),
                ("multi_chunk_exact", deflated_130k + b"\x00", 131072),
                ("multi_input_chunk_level0", deflated_192k_stored + b"\x00", 196608),
            ):
                with self.subTest(valid_compressed=label):
                    comp_recs = [dict(r) for r in valid_recs]
                    comp_recs[0].update(flags=0xb, decoded_size=decoded_sz, stored=payload,
                                        stored_bytes=len(payload))
                    pack.write_bytes(mod.pack_container(comp_recs))
                    proc = run_verify(pack, "gp104-runtime")
                    self.assertEqual(proc.returncode, 0, proc.stderr)

            for case, payload, decoded_sz, err_pat in (
                ("invalid_block_type", b"\xff\xff\xff\xff", 16, "invalid compressed payload"),
                ("unterminated_dummy", b"abcd", 16, "compressed size mismatch"),
                ("truncated_stream", deflated_16[:-2], 16, "compressed size mismatch|invalid compressed payload"),
                ("decoded_too_short", raw_deflate(b"short12bytes"), 16, "compressed size mismatch"),
                ("decoded_too_long", raw_deflate(b"0123456789abcdefXXXX"), 16, "compressed size mismatch"),
                ("multi_chunk_too_long", deflated_130k, 131071, "compressed size mismatch"),
                ("multi_chunk_exact_boundary_overrun", deflated_130k, 65536, "compressed size mismatch"),
                ("multi_input_chunk_level0_overrun", deflated_192k_stored, 196607, "compressed size mismatch"),
            ):
                with self.subTest(compressed_case=case):
                    bad_comp = dict(valid_recs[0], flags=1, decoded_size=decoded_sz,
                                    stored=payload, stored_bytes=len(payload))
                    pack.write_bytes(mod.pack_container([bad_comp, *valid_recs[1:]]))
                    with self.assertRaisesRegex(SystemExit, err_pat):
                        mod.verify_pack(pack, "gp104-runtime")

            for flags, decoded, stored in ((0, 0, b""), (1, 0, b"abcd"), (1, 4, b"")):
                with self.subTest(flags=flags, decoded=decoded, stored=stored):
                    empty = dict(valid_recs[0], flags=flags, decoded_size=decoded,
                                 stored=stored, stored_bytes=len(stored))
                    pack.write_bytes(mod.pack_container([empty, *valid_recs[1:]]))
                    with self.assertRaisesRegex(SystemExit, "empty record"):
                        mod.verify_pack(pack, "gp104-runtime")

            # Stored-only record (flags & 1 == 0) with decoded_size != stored_bytes is rejected.
            bad_size_recs = [dict(r) for r in valid_recs]
            bad_size_recs[0]["decoded_size"] = 8
            pack.write_bytes(mod.pack_container(bad_size_recs))
            proc = run_verify(pack, "gp104-runtime")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("stored-only size mismatch", proc.stderr)

            # Missing a required runtime tag (ACR load/unload or SEC2 loader) fails.
            for missing_bundle, missing_tag in (
                (0x1143150, 0x3a), (0x11401d8, 0x12), (0x11413c0, 0x23), (0x11410e8, 0x3b),
            ):
                missing_tag_recs = [
                    r for r in valid_recs
                    if not (r["bundle"] == missing_bundle and r["tag"] == missing_tag)
                ]
                pack.write_bytes(mod.pack_container(missing_tag_recs))
                proc = run_verify(pack, "gp104-runtime")
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(hex(missing_tag), proc.stderr)

            # Record count above runtime MAX_RECORDS (4096) is rejected.
            too_many_recs = [dict(r) for r in valid_recs]
            extra_desc = 0x20000
            while len(too_many_recs) <= mod.MAX_RECORDS:
                too_many_recs.append({
                    "descriptor": extra_desc,
                    "bundle": 0,
                    "tag": 0,
                    "decoded_size": 0,
                    "stored_bytes": 0,
                    "flags": 0,
                    "stored": b"",
                })
                extra_desc += 1
            pack.write_bytes(mod.pack_container(too_many_recs))
            proc = run_verify(pack, "gp104-runtime")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("invalid record count", proc.stderr)

            # gv100 family passes with required bundles, direct descriptors, and ACR/LS/MINION/NVDEC tags.
            gv_pack = Path(td) / "gv100.fw"
            nvdec = (0x1146eb0, 0x1146be8)
            fallback = (0x23, 0x18)
            gv_bundles, gv_directs, _ = mod._expected_family_spec("gv100")
            gv_tags = {
                0x11430c8: (0x26, 0x1a, 0x24, 0x19, 0x3b, 0x3a, 0x39, 0x3d),
                0x11401d8: (0x12, 0x23),
                0x1141350: (0x26, 0x1a, 0x24, 0x19),
                0x1141058: (0x3b, 0x3a, 0x39, 0x3d),
                0x1143718: (0x12, 0x23),
                0x1140490: (0x23, 0x12, 0x27),
                0x1143968: (0x23, 0x18),
                **dict.fromkeys(nvdec, (0x31, 0x32, 0x0d, 0x0e)),
            }

            def gv_records(images):
                return make_recs(
                    gv_bundles,
                    gv_directs,
                    ((b, t) for b, tags in gv_tags.items() for t in tags + images.get(b, ())),
                )

            gv_recs = gv_records(dict.fromkeys(nvdec, fallback))
            gv_pack.write_bytes(mod.pack_container(gv_recs))
            proc = run_verify(gv_pack, "gv100")
            self.assertEqual(proc.returncode, 0, proc.stderr)

            def assert_missing_tag(bundle, tag):
                with self.assertRaises(SystemExit) as error:
                    mod.main(["--verify-pack", str(gv_pack), "--family", "gv100"])
                self.assertIn(str((hex(bundle), hex(tag))), str(error.exception))

            # Keep each bundle present while removing one runtime prerequisite.
            for bundle, tags in gv_tags.items():
                for tag in tags:
                    with self.subTest(bundle=hex(bundle), tag=hex(tag)):
                        gv_pack.write_bytes(mod.pack_container([
                            r for r in gv_recs if (r["bundle"], r["tag"]) != (bundle, tag)
                        ]))
                        assert_missing_tag(bundle, tag)

            # Missing bundle-carried GV100 direct descriptors (PMU/SEC2 LS, MINION) fail by ID.
            for missing_desc in (0x114f6e0, 0x1153b38, 0x114f3e0, 0x114f3f8):
                with self.subTest(gv100_missing_desc=hex(missing_desc)):
                    gv_pack.write_bytes(mod.pack_container([
                        r for r in gv_recs if r["descriptor"] != missing_desc
                    ]))
                    with self.assertRaisesRegex(SystemExit, hex(missing_desc)):
                        mod.verify_pack(gv_pack, "gv100")

            # Vary just one bundle; the other cannot supply its image or layout.
            for bundle in nvdec:
                images = dict.fromkeys(nvdec, fallback)
                for tags, missing in (
                    ((0x24, 0x19, 0x26, 0x1a), None),
                    ((0x24, 0x19) + fallback, None), ((0x26, 0x1a) + fallback, None),
                    ((), 0x23), ((0x23,), 0x18), ((0x18,), 0x23),
                    ((0x24, 0x19), 0x23), ((0x26, 0x1a), 0x23),
                    ((0x24,) + fallback, 0x19), ((0x26,) + fallback, 0x1a),
                ):
                    with self.subTest(bundle=hex(bundle), images=tags):
                        images[bundle] = tags
                        gv_pack.write_bytes(mod.pack_container(gv_records(images)))
                        if missing is None:
                            mod.verify_pack(gv_pack, "gv100")
                        else:
                            assert_missing_tag(bundle, missing)

            # --family all is refused by --verify-pack.
            proc = run_verify(pack, "all")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("single family", proc.stderr)

            # --verify-pack and --check are mutually exclusive.
            proc = run_verify(pack, "gp104-runtime", "--check")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("not allowed with argument", proc.stderr)

            # Legacy ACR image (0x23) and layout (0x18) tags are required while keeping the bundle present;
            # shared GP100 descriptors emitted under bundle 0x1143740 still satisfy descriptor checks.
            for fam, acr_bundle in (("gm20x", 0x11432b8), ("gp100", 0x1143290), ("gp10x", 0x1143150)):
                fam_bundles, fam_directs, fam_tags = mod._expected_family_spec(fam)
                fam_pack = Path(td) / f"{fam}-acr.fw"
                fam_recs = make_recs(fam_bundles, fam_directs, fam_tags)
                if fam == "gp100":
                    for idx, desc in enumerate((0x114f6b0, 0x114f6c8), start=0x10):
                        for r in fam_recs:
                            if r["descriptor"] == desc:
                                r["bundle"] = 0x1143740
                                r["tag"] = idx
                fam_pack.write_bytes(mod.pack_container(fam_recs))
                mod.verify_pack(fam_pack, fam)
                for missing_tag in (0x23, 0x18):
                    with self.subTest(family=fam, acr_bundle=hex(acr_bundle), missing_tag=hex(missing_tag)):
                        fam_pack.write_bytes(mod.pack_container([
                            r for r in fam_recs if (r["bundle"], r["tag"]) != (acr_bundle, missing_tag)
                        ]))
                        with self.assertRaises(SystemExit) as error:
                            mod.verify_pack(fam_pack, fam)
                        self.assertIn(str((hex(acr_bundle), hex(missing_tag))), str(error.exception))

            # Missing PMU HS boot loader header/code descriptor fails even when bundle 0x11432e0 is present.
            for fam in ("gp10x", "gp104-runtime"):
                fam_bundles, fam_directs, fam_tags = mod._expected_family_spec(fam)
                fam_pack = Path(td) / f"{fam}.fw"
                fam_recs = make_recs(fam_bundles, fam_directs, fam_tags)
                fam_pack.write_bytes(mod.pack_container(fam_recs))
                mod.verify_pack(fam_pack, fam)
                for missing_desc in (0x114fb00, 0x114fb18):
                    with self.subTest(family=fam, missing_desc=hex(missing_desc)):
                        fam_pack.write_bytes(mod.pack_container([
                            r for r in fam_recs if r["descriptor"] != missing_desc
                        ]))
                        with self.assertRaisesRegex(SystemExit, hex(missing_desc)):
                            mod.verify_pack(fam_pack, fam)

            # Missing required direct descriptor fails and names the missing ID.
            stale_blob = mod.pack_container(make_recs(bundles, (), req_tags))
            pack.write_bytes(stale_blob)
            proc = run_verify(pack, "gp104-runtime")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("0x114b120", proc.stderr)

            # Duplicate descriptor ID is rejected.
            dup_recs = [dict(r) for r in valid_recs]
            dup_recs.append(dict(dup_recs[-1]))
            pack.write_bytes(mod.pack_container(dup_recs))
            proc = run_verify(pack, "gp104-runtime")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("duplicate descriptor", proc.stderr)

            # Corrupted payload byte fails SHA-256 verification.
            corrupt = bytearray(valid_blob)
            corrupt[-1] ^= 0xff
            pack.write_bytes(bytes(corrupt))
            proc = run_verify(pack, "gp104-runtime")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("digest mismatch", proc.stderr)

            # Overlapping or repeated payload ranges are rejected (prevents hash amplification).
            first_off, = struct.unpack_from("<I", valid_blob, 48 + 24)
            second_off, = struct.unpack_from("<I", valid_blob, 48 + 64 + 24)
            for label, patch in (
                ("identical_range", lambda b: struct.pack_into("<I", b, 48 + 64 + 24, first_off)),
                ("partial_overlap", lambda b: struct.pack_into("<I", b, 48 + 16, second_off - first_off + 2)),
            ):
                with self.subTest(overlap=label):
                    bad = bytearray(valid_blob)
                    patch(bad)
                    if label == "partial_overlap":
                        struct.pack_into("<I", bad, 48 + 12, second_off - first_off + 2)
                    pack.write_bytes(bytes(bad))
                    with self.assertRaisesRegex(SystemExit, "overlapping payload ranges"):
                        mod.verify_pack(pack, "gp104-runtime")

            # Header and record-table structural validation edge cases.
            for label, patch, expected_msg in (
                ("bad_magic", lambda b: b.__setitem__(slice(0, 8), b"BADMAGIC"), "bad magic"),
                ("bad_version", lambda b: struct.pack_into("<I", b, 8, 2), "version or source digest"),
                ("bad_source_digest", lambda b: b.__setitem__(16, b[16] ^ 0xff), "version or source digest"),
                ("zero_count", lambda b: struct.pack_into("<I", b, 12, 0), "invalid record count"),
                ("nonzero_reserved", lambda b: struct.pack_into("<I", b, 48 + 28, 1), "invalid record header"),
                ("misaligned_offset", lambda b: struct.pack_into("<I", b, 48 + 24, first_off + 4), "invalid record header"),
                ("offset_in_table", lambda b: struct.pack_into("<I", b, 48 + 24, 48), "invalid record header"),
                ("payload_overflow", lambda b: struct.pack_into("<I", b, 48 + 16, len(b)), "payload overflow"),
            ):
                with self.subTest(header_case=label):
                    bad = bytearray(valid_blob)
                    patch(bad)
                    pack.write_bytes(bytes(bad))
                    with self.assertRaisesRegex(SystemExit, expected_msg):
                        mod.verify_pack(pack, "gp104-runtime")


# TestDevLoopScripts mostly waits on the one-second polls of the scripts it runs, and each test has its own temporary tree, so its tests run in a thread pool.
# The slowest are submitted first, so that a free worker always takes the longest one left; a stale list only costs time.
SLOWEST_FIRST = (
    "test_staged_module_set_validates_vermagic_and_elf_abi_before_teardown",
    "test_restores_original_persistence_after_core_load",
    "test_persistence_needs_live_core_after_passive_check",
    "test_dev_reload_forwards_live_uvm_sysfs_compat_value",
    "test_unsafe_replacement_does_not_restart_persistence",
    "test_core_removal_refusal_restores_removed_bridges",
    "test_absent_or_inactive_persistence_needs_no_service_change",
    "test_mid_reload_rebuild_cannot_mix_staged_modules",
    "test_persistence_start_timeout_stops_reload_without_gpu_probe",
    "test_settle_failure_restores_persistence_before_reporting_exit_three",
)


class RecordedResult(unittest.TestResult):
    """One test's outcome calls, kept to be replayed on the run's result from the main thread."""

    def __init__(self):
        super().__init__()
        self.calls = []


for _name in ("addSuccess", "addError", "addFailure", "addSkip", "addExpectedFailure",
              "addUnexpectedSuccess", "addSubTest", "addDuration"):
    setattr(RecordedResult, _name, lambda self, *args, _name=_name: self.calls.append((_name, args)))


def run_recorded(test, failfast):
    recorded = RecordedResult()
    recorded.failfast = failfast  # a failed subtest then ends its test, as on the run's own result
    test.run(recorded)
    return test, recorded.calls


class ConcurrentSuite(unittest.TestSuite):
    """A suite that runs concurrently when it holds only TestDevLoopScripts tests, and as usual otherwise."""

    def run(self, result, debug=False):
        tests = list(self)
        if debug or not tests or not all(isinstance(test, TestDevLoopScripts) for test in tests):
            return super().run(result, debug)
        rank = {name: i for i, name in enumerate(SLOWEST_FIRST)}
        tests.sort(key=lambda test: rank.get(test._testMethodName, len(rank)))
        pool = ThreadPoolExecutor(min(8, 4 * (os.cpu_count() or 1)))
        try:
            futures = [pool.submit(run_recorded, test, result.failfast) for test in tests]
            for future in as_completed(futures):
                if future.cancelled():
                    continue
                test, calls = future.result()
                result.startTest(test)
                for name, args in calls:
                    getattr(result, name)(*args)
                result.stopTest(test)
                if result.shouldStop:  # -f after a failure, or -c after Ctrl-C: start no queued test, report the running ones
                    for queued in futures:
                        queued.cancel()
        finally:
            pool.shutdown(cancel_futures=True)  # an interrupted run starts no further test
        return result


if __name__ == "__main__":
    loader = unittest.TestLoader()
    loader.suiteClass = ConcurrentSuite
    unittest.main(testLoader=loader)
