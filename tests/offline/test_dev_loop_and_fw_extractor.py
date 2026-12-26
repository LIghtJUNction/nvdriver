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

REPO = Path(__file__).resolve().parents[2]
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
            proc = subprocess.run(["sh", "-n", str(REPO / rel)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"{rel} syntax error: {proc.stderr}")

    def test_dev_mode_and_health_reject_bad_args(self):
        for cmd in (
            ["sh", str(REPO / "tools/dev_mode.sh"), "bogus"],
            ["sh", str(REPO / "tools/dev_mode.sh"), "status", "extra"],
            ["sh", str(REPO / "tools/dev_health.sh"), "bogus"],
            ["sh", str(REPO / "tools/dev_health.sh"), "pre", "extra"],
        ):
            proc = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 2, f"expected exit 2 for {cmd}, got {proc.returncode}")

    def test_dev_reload_rejects_malformed_and_missing_bdf(self):
        for bad_bdf in ("", "0000:01:00.0/../../x", "ZZZZ:01:00.0", "0000:ff:1f.7"):
            env = os.environ.copy()
            env["NV_RS_DEV_RELOAD_BDF"] = bad_bdf
            proc = subprocess.run(
                ["sh", str(REPO / "tools/dev_reload.sh")],
                env=env,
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
                        env=run_env, capture_output=True, text=True, timeout=20,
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
                         str(workload), *args], env=env, capture_output=True, text=True,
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
                    proc = subprocess.run(["sh", str(script), "restore"], env=env,
                                          capture_output=True, text=True, timeout=5)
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
                env=env, capture_output=True, text=True, timeout=5,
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
            proc = subprocess.run(["bash", str(script), *args], env=env,
                                  capture_output=True, text=True, timeout=5)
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
                        capture_output=True, text=True,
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
                    capture_output=True, text=True,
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
            capture_output=True,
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

        # Bundle entries: the boot loader and PMU pairs as the tool names them, one record elsewhere.
        entries = {0x11432e0: ((0x12, 0x114fb00), (0x23, 0x114fb18)),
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
                        *mod.GP104_WPR_DESCRIPTORS, *mod.GP100_WPR_DESCRIPTORS,
                        *mod.GM107_GR_DESCRIPTORS):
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
                         list(mod.GP104_WPR_DESCRIPTORS))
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
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(out_gm.exists(), "--check must never write gm20x.fw")

            # Extract gm20x.fw, then --check must pass
            proc = subprocess.run(
                [sys.executable, str(REPO / "tools/extract_gv100_firmware.py"),
                 "--rm-object", str(STOCK_OBJ), "--family", "gm20x",
                 "--out", str(out_gv), "--manifest", str(manifest)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(out_gm.is_file())

            proc = subprocess.run(
                [sys.executable, str(REPO / "tools/extract_gv100_firmware.py"),
                 "--rm-object", str(STOCK_OBJ), "--family", "gm20x",
                 "--out", str(out_gv), "--manifest", str(manifest), "--check"],
                capture_output=True,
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
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)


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
