#!/usr/bin/env python3
"""Exercise the real alias helper without mounting or changing host devices."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = Path(os.environ.get("NV_BIND_NODE_SCRIPT", str(ROOT / "tools/bind_dev_nodes.sh")))
COMMAND = r'''
import json, os, subprocess, sys
from pathlib import Path
root = Path(os.environ["NODE_FIXTURE_ROOT"])
name, args = Path(sys.argv[0]).name, sys.argv[1:]
state = root / "mounts.json"
chars_file = root / "chars.json"
mounts = json.loads(state.read_text()) if state.exists() else {}
chars = json.loads(chars_file.read_text()) if chars_file.exists() else {}
with (root / "commands.jsonl").open("a") as stream:
    stream.write(json.dumps([name, *args]) + "\n")
def path(value, write=False):
    result = Path(value)
    if not result.is_absolute() or not result.parent.resolve().is_relative_to(root):
        raise RuntimeError("path outside fixture")
    if write:
        allowed = result.parent == root / "dev" or (
            result.parent == root / "dev/nvidia-caps" and
            result.name in ("nvidia-cap1", "nvidia-cap2", "nvidia-cap4323"))
        if not allowed or result.name.startswith("nvidia-rs-"):
            raise RuntimeError("unexpected device mutation")
    return result
def flag(target):
    return Path(str(root / "char-flags") + str(target))
def mark_char(target):
    marker = flag(target)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
def char_id(target):
    if str(target) in chars and target.exists() and not target.is_symlink():
        return chars[str(target)]
    info = target.stat()
    return f"{os.major(info.st_rdev):x}:{os.minor(info.st_rdev):x}"
def save():
    state.write_text(json.dumps(mounts))
    chars_file.write_text(json.dumps(chars))
def run():
    if name == "mountpoint":
        target = path(args[-1])
        if target.name == os.environ.get("NODE_MOUNTPOINT_ERROR"):
            return 1
        if target.is_symlink():
            return subprocess.run([os.environ["NODE_REAL_MOUNTPOINT"], *args]).returncode
        return 0 if target.name in mounts else 32
    if name == "stat":
        target = path(args[-1])
        target = Path(mounts.get(target.name, str(target)))
        print(char_id(target))
        return 0
    if name == "mount":
        assert len(args) == 3 and args[0] == "--bind"
        source, target = path(args[1]), path(args[2], True)
        once = root / "failed-once"
        if target.name == os.environ.get("NODE_FAIL_ONCE") and not once.exists():
            once.touch()
            return 7
        mounts[target.name] = str(source)
        mark_char(target)
        save()
        if target.name == os.environ.get("NODE_DROP_AFTER_MOUNT"):
            dropped = root / "dev" / os.environ["NODE_DROP_SOURCE"]
            assert dropped.name.startswith("nvidia-rs-")
            dropped.unlink()
        return 0
    if name == "umount":
        target = path(args[-1], True)
        if target.name not in mounts:
            return 32
        del mounts[target.name]
        flag(target).unlink(missing_ok=True)
        save()
        return 0
    if name == "touch":
        path(args[-1], True).touch()
        return 0
    if name == "rm":
        for value in args:
            if not value.startswith("-"):
                target = path(value, True)
                target.unlink(missing_ok=True)
                flag(target).unlink(missing_ok=True)
                chars.pop(str(target), None)
        save()
        return 0
    if name == "mkdir":
        target = path(args[-1], True)
        assert target == root / "dev/nvidia-caps"
        target.mkdir(parents=True, exist_ok=True)
        return 0
    if name == "rmdir":
        target = path(args[-1], True)
        assert target == root / "dev/nvidia-caps"
        try:
            target.rmdir()
        except OSError:
            return 1
        return 0
    if name == "mknod":
        assert args[-3] == "c"
        target = path(args[-4], True)
        if target.name == os.environ.get("NODE_MKNOD_FAIL"):
            return 7
        if target.exists() or target.is_symlink():
            return 1
        target.touch()
        chars[str(target)] = f"{int(args[-2]):x}:{int(args[-1]):x}"
        mark_char(target)
        save()
        return 0
    if name in ("grep", "awk", "cat"):
        executable = os.environ["NODE_REAL_" + name.upper()]
        return subprocess.run([executable, *args]).returncode
    raise RuntimeError("unexpected command " + repr([name, *args]))
try:
    sys.exit(run())
except Exception as error:
    print("fixture refusal: " + str(error), file=sys.stderr)
    sys.exit(97)
'''


class AliasSelectionTests(unittest.TestCase):
    def setUp(self):
        self.bash = shutil.which("bash")
        self.mountpoint = shutil.which("mountpoint")
        if self.bash is None or self.mountpoint is None or not stat.S_ISCHR(Path("/dev/null").stat().st_mode):
            self.skipTest("requires Bash, util-linux mountpoint and /dev/null")
        folder = tempfile.TemporaryDirectory(prefix="nv-alias-select-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for name in ("dev", "sys", "proc", "bin", "char-flags"):
            (self.root / name).mkdir()
        source = SOURCE.read_text()
        for name in ("dev", "sys", "proc"):
            source = source.replace(f"/{name}/", f"{self.root}/{name}/")
        self.script = self.root / "bind.sh"
        self.script.write_text(source)
        for suffix in ("rmapi-ctl", "rmapi-gpu0", "rmapi-gpu1", "uvm", "modeset"):
            (self.root / "dev" / ("nvidia-rs-" + suffix)).symlink_to("/dev/null")
        self.sentinel = self.root / "sentinel"
        self.sentinel.write_bytes(b"unselected content\n")
        self.ctl = self.root / "dev/nvidiactl"
        self.ctl.symlink_to(self.sentinel)
        caps = self.root / "dev/nvidia-caps"
        caps.mkdir()
        self.cap = caps / "nvidia-cap1"
        self.cap.symlink_to(self.sentinel)
        self.write_devices(240)
        command = self.root / "command.py"
        command.write_text(f"#!{sys.executable}\n" + COMMAND)
        command.chmod(0o755)
        for name in ("mountpoint", "stat", "mount", "umount", "touch", "rm",
                     "grep", "awk", "cat", "mkdir", "mknod", "rmdir"):
            (self.root / "bin" / name).symlink_to(command)
        self.env = dict(os.environ, PATH=str(self.root / "bin"), NODE_FIXTURE_ROOT=str(self.root),
                        NODE_REAL_MOUNTPOINT=self.mountpoint,
                        NODE_REAL_GREP=shutil.which("grep"), NODE_REAL_AWK=shutil.which("awk"),
                        NODE_REAL_CAT=shutil.which("cat"))
        predicate = self.root / "predicates.sh"
        predicate.write_text(
            '[() {\n'
            '    if builtin [ "$#" -eq 4 ] && builtin [ "$1" = "!" ] && '
            '{ builtin [ "$2" = "-c" ] || builtin [ "$2" = "-f" ]; }; then\n'
            '        shift\n'
            '        if [ "$@"; then return 1; else return 0; fi\n'
            '    fi\n'
            '    if builtin [ "$#" -eq 3 ] && '
            'builtin [ "$3" = "]" ] && '
            '{ builtin [ "$1" = "-c" ] || builtin [ "$1" = "-f" ]; }; then\n'
            '        case "$2" in "$NODE_FIXTURE_ROOT"/dev/*)\n'
            '            if builtin [ -e "$2" ] && builtin [ ! -L "$2" ] && '
            'builtin [ -e "$NODE_FIXTURE_ROOT/char-flags$2" ]; then\n'
            '                builtin [ "$1" = "-c" ]; return "$?"\n'
            '            fi\n'
            '        esac\n'
            '    fi\n'
            '    builtin [ "$@"\n'
            '}\n'
        )
        self.env["BASH_ENV"] = str(predicate)
        self.original = self.unselected()

    def unselected(self):
        return (self.ctl.lstat().st_ino, os.readlink(self.ctl),
                self.cap.lstat().st_ino, os.readlink(self.cap), self.sentinel.read_bytes())

    def mounted(self):
        state = self.root / "mounts.json"
        return json.loads(state.read_text()) if state.exists() else {}

    def write_devices(self, caps_major, *, native=False):
        lines = ["Character devices:"]
        if native:
            lines.extend(("195 nvidia-ctl", "195 nvidia-gpu"))
        if caps_major is not None:
            lines.append(f"{caps_major} nvidia-caps")
        lines.extend(("", "Block devices:", ""))
        (self.root / "proc/devices").write_text("\n".join(lines))

    def invoke(self, *arguments):
        if self.env.get("NODE_NATIVE_MAJOR") == "1":
            self.write_devices(240, native=True)
        return subprocess.run([self.bash, str(self.script), *arguments],
                              env=self.env, capture_output=True, text=True, timeout=10)

    def run_helper(self, *aliases, mode="--bind"):
        return self.invoke(mode, "--only", *aliases)

    def calls(self, name):
        log = self.root / "commands.jsonl"
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [row for row in rows if row[0] == name]

    def fake_chars(self):
        state = self.root / "chars.json"
        return json.loads(state.read_text()) if state.exists() else {}

    def unrelated_caps_link(self):
        link = self.root / "dev/nvidia-caps/unrelated-link"
        link.symlink_to(self.sentinel)
        return link, link.lstat().st_ino

    def assert_unrelated_link(self, link, inode):
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.lstat().st_ino, inode)
        self.assertEqual(link.readlink(), self.sentinel)
        self.assertEqual(self.sentinel.read_bytes(), b"unselected content\n")
        self.assertTrue(self.ctl.is_symlink())
        self.assertEqual(self.ctl.lstat().st_ino, self.original[0])

    def test_selected_gpu_preserves_unselected_control_and_caps(self):
        result = self.run_helper("nvidia0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(self.mounted()), {"nvidia0"})
        self.assertFalse((self.root / "dev/nvidia1").exists())
        self.assertEqual(self.unselected(), self.original)

    def test_partial_failure_can_retry_without_rebinding_the_first_gpu(self):
        self.env["NODE_FAIL_ONCE"] = "nvidia1"
        failed = self.run_helper("nvidia0", "nvidia1")
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(set(self.mounted()), {"nvidia0"})
        self.assertFalse((self.root / "dev/nvidia1").exists())
        self.assertEqual(self.unselected(), self.original)
        result = self.run_helper("nvidia0", "nvidia1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(self.mounted()), {"nvidia0", "nvidia1"})
        self.assertEqual(self.unselected(), self.original)
        calls = [json.loads(line) for line in (self.root / "commands.jsonl").read_text().splitlines()]
        self.assertEqual(sum(call[0] == "mount" and Path(call[-1]).name == "nvidia0"
                             for call in calls), 1)

    def test_native_major_path_leaves_unselected_control_and_gpu_nodes_alone(self):
        self.env["NODE_NATIVE_MAJOR"] = "1"
        for name in ("nvidia0", "nvidia1"):
            (self.root / "dev" / name).symlink_to(self.sentinel)
        before = [(self.root / "dev" / name).lstat().st_ino for name in ("nvidia0", "nvidia1")]
        result = self.run_helper("nvidia-uvm")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(self.mounted()), {"nvidia-uvm"})
        self.assertEqual(before, [(self.root / "dev" / name).lstat().st_ino
                                  for name in ("nvidia0", "nvidia1")])
        self.assertEqual(self.unselected(), self.original)

    def test_mountpoint_error_preserves_selected_existing_path(self):
        selected = self.root / "dev/nvidia0"
        selected.symlink_to(self.sentinel)
        inode = selected.lstat().st_ino
        self.env["NODE_MOUNTPOINT_ERROR"] = "nvidia0"
        for mode in ("--bind", "--unbind"):
            with self.subTest(mode=mode):
                result = self.run_helper("nvidia0", mode=mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("cannot inspect mount state", result.stderr)
                self.assertEqual(selected.lstat().st_ino, inode)
                self.assertEqual(self.unselected(), self.original)
                self.assertEqual(self.mounted(), {})

    def test_selected_symlink_does_not_follow_an_unrelated_mount(self):
        selected = self.root / "dev/nvidia0"
        selected.symlink_to("/")
        result = self.run_helper("nvidia0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(selected.is_symlink())
        self.assertEqual(set(self.mounted()), {"nvidia0"})
        calls = [json.loads(line) for line in (self.root / "commands.jsonl").read_text().splitlines()]
        self.assertFalse(any(call[0] == "umount" for call in calls))
        self.assertEqual(self.unselected(), self.original)

    def test_selected_unbind_preserves_other_mounts_and_caps(self):
        result = self.run_helper("nvidia0", "nvidia1")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.run_helper("nvidia0", mode="--unbind")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(self.mounted()), {"nvidia1"})
        self.assertFalse((self.root / "dev/nvidia0").exists())
        self.assertEqual(self.unselected(), self.original)


    def test_caps_follow_dynamic_major_and_are_idempotent(self):
        extra, inode = self.unrelated_caps_link()
        for major in (240, 241):
            self.write_devices(major)
            result = self.invoke("--reconcile-caps")
            self.assertEqual(result.returncode, 0, result.stderr)
            for minor in (1, 2, 4323):
                target = self.root / "dev/nvidia-caps" / f"nvidia-cap{minor}"
                self.assertFalse(target.is_symlink())
                self.assertEqual(self.fake_chars()[str(target)], f"{major:x}:{minor:x}")
            self.assert_unrelated_link(extra, inode)
            self.assertEqual(self.mounted(), {})
        before = [path.lstat().st_ino for path in sorted((self.root / "dev/nvidia-caps").glob("nvidia-cap*"))]
        count = len(self.calls("mknod"))
        self.assertEqual(count, 6)
        result = self.invoke("--reconcile-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls("mknod")), count)
        self.assertEqual(before, [path.lstat().st_ino for path in sorted((self.root / "dev/nvidia-caps").glob("nvidia-cap*"))])
        self.assert_unrelated_link(extra, inode)

    def test_caps_mknod_failure_is_reported(self):
        extra, inode = self.unrelated_caps_link()
        self.env["NODE_MKNOD_FAIL"] = "nvidia-cap2"
        result = self.invoke("--reconcile-caps")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.calls("mknod"))
        self.assert_unrelated_link(extra, inode)
        self.assertEqual(self.mounted(), {})

    def test_caps_directory_symlink_is_refused(self):
        self.cap.unlink()
        directory = self.root / "dev/nvidia-caps"
        directory.rmdir()
        external = self.root / "untouched-caps"
        external.mkdir()
        marker = external / "nvidia-cap1"
        marker.write_text("preserve this target")
        directory.symlink_to(external)
        inode = directory.lstat().st_ino
        result = self.invoke("--reconcile-caps")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(directory.is_symlink())
        self.assertEqual(directory.lstat().st_ino, inode)
        self.assertEqual(marker.read_text(), "preserve this target")
        self.assertFalse(self.calls("rm") + self.calls("mknod") + self.calls("mkdir"))

    def test_missing_selected_uvm_aborts_before_gpu_changes(self):
        (self.root / "dev/nvidia-rs-uvm").unlink()
        result = self.run_helper("nvidia0", "nvidia-uvm")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.mounted(), {})
        self.assertFalse(self.calls("mount") + self.calls("rm") + self.calls("mknod"))
        self.assertEqual(self.unselected(), self.original)

    def test_stock_modeset_refuses_selection_before_gpu_changes(self):
        (self.root / "sys/module/nvidia_modeset").mkdir(parents=True)
        result = self.run_helper("nvidia0", "nvidia-modeset")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.mounted(), {})
        self.assertFalse(self.calls("mount") + self.calls("rm") + self.calls("mknod"))
        self.assertEqual(self.unselected(), self.original)

    def test_source_disappearing_after_first_bind_is_reported(self):
        self.env["NODE_DROP_AFTER_MOUNT"] = "nvidia0"
        self.env["NODE_DROP_SOURCE"] = "nvidia-rs-rmapi-gpu1"
        result = self.run_helper("nvidia0", "nvidia1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(set(self.mounted()), {"nvidia0"})
        self.assertFalse((self.root / "dev/nvidia1").exists())
        self.assertEqual(self.unselected(), self.original)

    def test_native_major_selected_control_and_gpu_are_accepted(self):
        self.env["NODE_NATIVE_MAJOR"] = "1"
        result = self.run_helper("nvidiactl", "nvidia1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.fake_chars()[str(self.ctl)], "c3:ff")
        self.assertEqual(self.fake_chars()[str(self.root / "dev/nvidia1")], "c3:1")
        self.assertEqual(self.mounted(), {})
        self.assertFalse((self.root / "dev/nvidia0").exists())
        self.assertTrue(self.cap.is_symlink())
        self.assertEqual(self.cap.lstat().st_ino, self.original[2])
        self.assertEqual(self.sentinel.read_bytes(), b"unselected content\n")

    def test_caps_without_registered_major_remove_only_managed_nodes(self):
        extra, inode = self.unrelated_caps_link()
        result = self.invoke("--reconcile-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        retained = self.root / "dev/nvidia-caps/nvidia-cap2"
        retained.unlink()
        retained.symlink_to(self.sentinel)
        retained_inode = retained.lstat().st_ino
        self.write_devices(None)
        result = self.invoke("--reconcile-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap1").exists())
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap4323").exists())
        self.assertTrue(retained.is_symlink())
        self.assertEqual(retained.lstat().st_ino, retained_inode)
        self.assert_unrelated_link(extra, inode)

    def test_no_caps_major_does_not_create_a_directory(self):
        self.cap.unlink()
        (self.root / "dev/nvidia-caps").rmdir()
        self.write_devices(None)
        result = self.invoke("--reconcile-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "dev/nvidia-caps").exists())
        self.assertFalse(self.calls("mkdir") + self.calls("mknod"))
        self.assertTrue(self.ctl.is_symlink())
        self.assertEqual(self.ctl.lstat().st_ino, self.original[0])

    def test_full_bind_also_reconciles_caps(self):
        extra, inode = self.unrelated_caps_link()
        self.write_devices(242)
        result = self.invoke("--bind")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(self.mounted()), {"nvidiactl", "nvidia0", "nvidia1", "nvidia-uvm", "nvidia-modeset"})
        for minor in (1, 2, 4323):
            path = self.root / "dev/nvidia-caps" / f"nvidia-cap{minor}"
            self.assertEqual(self.fake_chars()[str(path)], f"f2:{minor:x}")
        self.assertTrue(extra.is_symlink())
        self.assertEqual(extra.lstat().st_ino, inode)
        self.assertEqual(self.sentinel.read_bytes(), b"unselected content\n")

    def test_caps_mode_rejects_additional_arguments_before_mutation(self):
        for arguments in (("--reconcile-caps", "--only", "nvidia0"),
                          ("--reconcile-caps", "nvidia0"),
                          ("--bind", "--reconcile-caps")):
            with self.subTest(arguments=arguments):
                result = self.invoke(*arguments)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.calls("rm") + self.calls("mkdir") + self.calls("mount") + self.calls("mknod"))
                self.assertEqual(self.unselected(), self.original)

    def test_caps_unreadable_device_table_fails_before_mutation(self):
        (self.root / "proc/devices").unlink()
        result = self.invoke("--reconcile-caps")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.calls("rm") + self.calls("mkdir") + self.calls("mknod"))
        self.assertEqual(self.unselected(), self.original)


if __name__ == "__main__":
    unittest.main()
