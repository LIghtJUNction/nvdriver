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
        caps_dir = root / "dev/nvidia-caps"
        if caps_dir.is_symlink() and (result == caps_dir or result.parent == caps_dir):
            raise RuntimeError("write through linked capability directory")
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
    resolved = target.resolve()
    if str(resolved) in chars and target.exists():
        return chars[str(resolved)]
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
        if target.name == os.environ.get("NODE_STAT_ERROR"):
            return 1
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
        if target.name == os.environ.get("NODE_RELINK_CAPS_AFTER_MOUNT"):
            caps_dir = root / "dev/nvidia-caps"
            caps_dir.rename(root / "original-caps")
            caps_dir.symlink_to(root / "replacement-caps")
        if target.name == os.environ.get("NODE_CHANGE_CAPS_MAJOR_AFTER_MOUNT"):
            devices = root / "proc/devices"
            lines = devices.read_text().splitlines()
            devices.write_text("\n".join(
                os.environ["NODE_NEW_CAPS_MAJOR"] + " nvidia-caps"
                if line.split()[1:] == ["nvidia-caps"] else line
                for line in lines) + "\n")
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
                if target.name == os.environ.get("NODE_RM_FAIL"):
                    return 7
                try:
                    target.unlink(missing_ok="-f" in args or "--force" in args)
                except FileNotFoundError:
                    return 1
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
                        NODE_REAL_CAT=shutil.which("cat"), NODE_REAL_READLINK=shutil.which("readlink"))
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
            '            if builtin [ -e "$2" ]; then\n'
            '                local node_predicate_path\n'
            '                node_predicate_path=$("$NODE_REAL_READLINK" -f -- "$2")\n'
            '                if builtin [ -e "$NODE_FIXTURE_ROOT/char-flags$node_predicate_path" ]; then\n'
            '                    builtin [ "$1" = "-c" ]; return "$?"\n'
            '                fi\n'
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

    def create_fake_char(self, name, major, minor):
        target = self.root / "dev/nvidia-caps" / name
        target.unlink(missing_ok=True)
        target.touch()
        resolved = target.resolve()
        chars = self.fake_chars()
        chars[str(resolved)] = f"{major:x}:{minor:x}"
        (self.root / "chars.json").write_text(json.dumps(chars))
        marker = Path(str(self.root / "char-flags") + str(resolved))
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        return target

    def forget_fake_char(self, target):
        resolved = target.resolve()
        chars = self.fake_chars()
        chars.pop(str(resolved), None)
        (self.root / "chars.json").write_text(json.dumps(chars))
        Path(str(self.root / "char-flags") + str(resolved)).unlink(missing_ok=True)
        target.unlink(missing_ok=True)

    def move_fake_char(self, target, destination):
        old = str(target.resolve())
        chars = self.fake_chars()
        destination.parent.mkdir(parents=True, exist_ok=True)
        target.rename(destination)
        chars[str(destination)] = chars.pop(old)
        (self.root / "chars.json").write_text(json.dumps(chars))
        Path(str(self.root / "char-flags") + old).unlink(missing_ok=True)
        marker = Path(str(self.root / "char-flags") + str(destination))
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()

    def linked_caps_directory(self):
        directory = self.root / "dev/nvidia-caps"
        owned = self.root / "owned-caps"
        directory.rename(owned)
        directory.symlink_to(owned)
        chars = self.fake_chars()
        for path in list(chars):
            if Path(path).parent == directory:
                replacement = str(owned / Path(path).name)
                chars[replacement] = chars.pop(path)
                Path(str(self.root / "char-flags") + path).unlink(missing_ok=True)
                marker = Path(str(self.root / "char-flags") + replacement)
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
        (self.root / "chars.json").write_text(json.dumps(chars))
        return owned

    def create_current_caps(self, major=240):
        return [self.create_fake_char(f"nvidia-cap{minor}", major, minor)
                for minor in (1, 2, 4323)]

    def caps_mutations(self):
        return [call for name in ("rm", "mknod", "mkdir", "rmdir", "umount", "mount")
                for call in self.calls(name)
                if any(str(self.root / "dev/nvidia-caps") in arg for arg in call[1:])]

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

    def test_caps_without_registered_major_preserve_all_nodes(self):
        extra, inode = self.unrelated_caps_link()
        result = self.invoke("--reconcile-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        paths = [self.root / "dev/nvidia-caps" / f"nvidia-cap{minor}"
                 for minor in (1, 2, 4323)]
        before = [path.lstat().st_ino for path in paths]
        removal_count = len(self.calls("rm"))
        self.write_devices(None)
        for mode in ("--reconcile-caps", "--unbind-caps"):
            with self.subTest(mode=mode):
                result = self.invoke(mode)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(before, [path.lstat().st_ino for path in paths])
                self.assertEqual(len(self.calls("rm")), removal_count)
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
                          ("--bind", "--reconcile-caps"),
                          ("--unbind-caps", "--only", "nvidia0"),
                          ("--unbind-caps", "nvidia0"),
                          ("--unbind", "--unbind-caps")):
            with self.subTest(arguments=arguments):
                result = self.invoke(*arguments)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.calls("rm") + self.calls("mkdir") + self.calls("mount") + self.calls("mknod"))
                self.assertEqual(self.unselected(), self.original)

    def test_caps_unreadable_device_table_fails_before_mutation(self):
        (self.root / "proc/devices").unlink()
        for mode in ("--reconcile-caps", "--unbind-caps"):
            with self.subTest(mode=mode):
                result = self.invoke(mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertFalse(self.calls("rm") + self.calls("mkdir") + self.calls("mknod"))
                self.assertEqual(self.unselected(), self.original)


    def test_unbind_caps_removes_only_matching_major_and_minor(self):
        extra, inode = self.unrelated_caps_link()
        matching = self.create_fake_char("nvidia-cap1", 240, 1)
        wrong_major = self.create_fake_char("nvidia-cap2", 241, 2)
        wrong_minor = self.create_fake_char("nvidia-cap4323", 240, 7)
        unrelated = self.create_fake_char("nvidia-cap9", 240, 9)
        directory = self.root / "dev/nvidia-caps/unrelated-directory"
        directory.mkdir()
        preserved = {path: path.lstat().st_ino for path in (wrong_major, wrong_minor, unrelated, directory)}
        result = self.invoke("--unbind-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(matching.exists())
        self.assertEqual(preserved, {path: path.lstat().st_ino for path in preserved})
        self.assertTrue((self.root / "dev/nvidia-caps").is_dir())
        self.assertFalse(self.calls("rmdir"))
        self.assert_unrelated_link(extra, inode)

    def test_unbind_caps_preserves_known_name_symlink(self):
        extra, inode = self.unrelated_caps_link()
        cap_inode = self.cap.lstat().st_ino
        for minor in (2, 4323):
            self.create_fake_char(f"nvidia-cap{minor}", 240, minor)
        result = self.invoke("--unbind-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.cap.is_symlink())
        self.assertEqual(self.cap.lstat().st_ino, cap_inode)
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap2").exists())
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap4323").exists())
        self.assert_unrelated_link(extra, inode)

    def test_caps_teardown_precedes_major_unregister_across_two_cycles(self):
        extra, inode = self.unrelated_caps_link()
        paths = [self.root / "dev/nvidia-caps" / f"nvidia-cap{minor}"
                 for minor in (1, 2, 4323)]
        for major in (240, 243):
            with self.subTest(major=major):
                self.write_devices(major)
                result = self.invoke("--reconcile-caps")
                self.assertEqual(result.returncode, 0, result.stderr)
                for path, minor in zip(paths, (1, 2, 4323)):
                    self.assertEqual(self.fake_chars()[str(path)], f"{major:x}:{minor:x}")
                result = self.invoke("--unbind-caps")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(all(not path.exists() for path in paths))
                self.write_devices(None)
                result = self.invoke("--unbind-caps")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue((self.root / "dev/nvidia-caps").is_dir())
                self.assert_unrelated_link(extra, inode)

    def test_unbind_caps_mounted_matching_node_aborts_before_any_removal(self):
        for minor in (1, 2, 4323):
            self.create_fake_char(f"nvidia-cap{minor}", 240, minor)
        target = self.root / "dev/nvidia-caps/nvidia-cap2"
        (self.root / "mounts.json").write_text(json.dumps({target.name: str(target)}))
        before = self.fake_chars()
        result = self.invoke("--unbind-caps")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.calls("rm") + self.calls("umount"))
        self.assertEqual(self.fake_chars(), before)
        self.assertTrue(all(Path(path).exists() for path in before))

    def test_unbind_caps_inspection_failure_aborts_before_any_removal(self):
        for minor in (1, 2, 4323):
            self.create_fake_char(f"nvidia-cap{minor}", 240, minor)
        before = self.fake_chars()
        for variable in ("NODE_STAT_ERROR", "NODE_MOUNTPOINT_ERROR"):
            with self.subTest(variable=variable):
                self.env[variable] = "nvidia-cap2"
                result = self.invoke("--unbind-caps")
                self.env.pop(variable)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertFalse(self.calls("rm") + self.calls("umount"))
                self.assertEqual(self.fake_chars(), before)
                self.assertTrue(all(Path(path).exists() for path in before))

    def test_caps_standalone_modes_refuse_stock_driver_before_mutation(self):
        module = self.root / "sys/module/nvidia"
        module.mkdir(parents=True)
        (module / "initstate").write_text("live\n")
        (self.root / "sys/bus/pci/drivers/nvidia").mkdir(parents=True)
        for mode in ("--reconcile-caps", "--unbind-caps"):
            with self.subTest(mode=mode):
                result = self.invoke(mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.calls("rm") + self.calls("mkdir") + self.calls("mknod"))
                self.assertEqual(self.unselected(), self.original)

    def test_unbind_caps_directory_symlink_is_refused(self):
        self.cap.unlink()
        directory = self.root / "dev/nvidia-caps"
        directory.rmdir()
        external = self.root / "untouched-caps"
        external.mkdir()
        marker = external / "nvidia-cap1"
        marker.write_text("preserve this target")
        directory.symlink_to(external)
        result = self.invoke("--unbind-caps")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(directory.is_symlink())
        self.assertEqual(marker.read_text(), "preserve this target")
        self.assertFalse(self.calls("rm") + self.calls("mknod") + self.calls("mkdir"))

    def test_full_unbind_preserves_caps_with_different_device_identity(self):
        extra, inode = self.unrelated_caps_link()
        matching = self.create_fake_char("nvidia-cap1", 240, 1)
        foreign = self.create_fake_char("nvidia-cap2", 241, 2)
        foreign_inode = foreign.lstat().st_ino
        result = self.invoke("--unbind")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(matching.exists())
        self.assertEqual(foreign.lstat().st_ino, foreign_inode)
        self.assertTrue((self.root / "dev/nvidia-caps").is_dir())
        self.assertFalse(self.calls("rmdir"))
        self.assert_unrelated_link(extra, inode)

    def test_selective_gpu_does_not_require_unselected_control_source(self):
        (self.root / "dev/nvidia-rs-rmapi-ctl").unlink()
        result = self.run_helper("nvidia0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(self.mounted()), {"nvidia0"})
        self.assertEqual(self.unselected(), self.original)

    def test_missing_requested_or_default_control_source_precedes_mutation(self):
        (self.root / "dev/nvidia-rs-rmapi-ctl").unlink()
        for arguments in (("--bind", "--only", "nvidia0", "nvidiactl"), ("--bind",)):
            with self.subTest(arguments=arguments):
                result = self.invoke(*arguments)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.mounted(), {})
                self.assertFalse(self.calls("rm") + self.calls("mount") + self.calls("mknod"))
                self.assertEqual(self.unselected(), self.original)

    def test_caps_invalid_registered_major_aborts_before_mutation(self):
        registrations = ("0 nvidia-caps", "-1 nvidia-caps", "abc nvidia-caps",
                         "000240 nvidia-caps", "240 nvidia-caps\n241 nvidia-caps",
                         "18446744073709551616 nvidia-caps")
        for registration in registrations:
            (self.root / "proc/devices").write_text(
                "Character devices:\n" + registration + "\n\nBlock devices:\n")
            for mode in ("--reconcile-caps", "--unbind-caps"):
                with self.subTest(registration=registration, mode=mode):
                    result = self.invoke(mode)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(self.calls("rm") + self.calls("mkdir") +
                                     self.calls("mknod") + self.calls("umount"))
                    self.assertEqual(self.unselected(), self.original)

    def test_caps_standalone_modes_do_not_require_control_source(self):
        (self.root / "dev/nvidia-rs-rmapi-ctl").unlink()
        result = self.invoke("--reconcile-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.fake_chars()), 3)
        result = self.invoke("--unbind-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.fake_chars(), {})
        self.assertEqual(self.ctl.lstat().st_ino, self.original[0])
        self.assertEqual(self.sentinel.read_bytes(), b"unselected content\n")


    def test_full_bind_accepts_correct_linked_caps_directory_read_only(self):
        paths = self.create_current_caps()
        before = [path.lstat().st_ino for path in paths]
        owned = self.linked_caps_directory()
        directory_inode = (self.root / "dev/nvidia-caps").lstat().st_ino
        result = self.invoke("--bind")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(self.mounted()), {"nvidiactl", "nvidia0", "nvidia1", "nvidia-uvm", "nvidia-modeset"})
        self.assertTrue((self.root / "dev/nvidia-caps").is_symlink())
        self.assertEqual((self.root / "dev/nvidia-caps").lstat().st_ino, directory_inode)
        self.assertEqual(before, [(owned / path.name).lstat().st_ino for path in paths])
        self.assertFalse(self.caps_mutations())
        self.assertEqual(self.sentinel.read_bytes(), b"unselected content\n")

    def test_full_bind_refuses_invalid_linked_caps_before_alias_mutation(self):
        self.create_current_caps()
        self.linked_caps_directory()
        target = self.root / "dev/nvidia-caps/nvidia-cap2"
        for invalid in ("mismatch", "missing", "noncharacter"):
            with self.subTest(layout=invalid):
                self.create_fake_char("nvidia-cap2", 241 if invalid == "mismatch" else 240, 2)
                if invalid != "mismatch":
                    self.forget_fake_char(target)
                    if invalid == "noncharacter":
                        target.write_text("not a device")
                result = self.invoke("--bind")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.mounted(), {})
                self.assertFalse(self.calls("rm") + self.calls("mount") + self.calls("mknod"))
                self.assertEqual(self.ctl.lstat().st_ino, self.original[0])

    def test_full_bind_accepts_correct_managed_node_links_and_mounts_read_only(self):
        paths = self.create_current_caps()
        linked = paths[0]
        owned = self.root / "retained-cap-nodes/nvidia-cap1"
        self.move_fake_char(linked, owned)
        linked.symlink_to(owned)
        mounted = paths[1]
        (self.root / "mounts.json").write_text(json.dumps({mounted.name: str(mounted)}))
        before = [path.lstat().st_ino for path in paths]
        result = self.invoke("--bind")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(before, [path.lstat().st_ino for path in paths])
        self.assertTrue(linked.is_symlink())
        self.assertEqual(linked.readlink(), owned)
        self.assertIn(mounted.name, self.mounted())
        self.assertFalse(self.caps_mutations())

    def test_full_bind_refuses_mismatched_mounted_caps_before_alias_mutation(self):
        self.create_current_caps()
        mounted = self.create_fake_char("nvidia-cap2", 241, 2)
        (self.root / "mounts.json").write_text(json.dumps({mounted.name: str(mounted)}))
        result = self.invoke("--bind")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(set(self.mounted()), {"nvidia-cap2"})
        self.assertFalse(self.calls("rm") + self.calls("mount") + self.calls("mknod") + self.calls("umount"))
        self.assertEqual(self.ctl.lstat().st_ino, self.original[0])

    def test_full_bind_caps_inspection_errors_precede_alias_mutation(self):
        self.create_current_caps()
        self.create_fake_char("nvidia-cap2", 241, 2)
        for variable in ("NODE_STAT_ERROR", "NODE_MOUNTPOINT_ERROR"):
            with self.subTest(variable=variable):
                self.env[variable] = "nvidia-cap2"
                result = self.invoke("--bind")
                self.env.pop(variable)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.mounted(), {})
                self.assertFalse(self.calls("rm") + self.calls("mount") + self.calls("mknod"))
                self.assertEqual(self.ctl.lstat().st_ino, self.original[0])

    def test_caps_directory_changed_during_bind_is_revalidated_without_writes(self):
        paths = self.create_current_caps()
        before = [path.lstat().st_ino for path in paths]
        replacement = self.root / "replacement-caps"
        replacement.mkdir()
        marker = replacement / "nvidia-cap1"
        marker.write_text("new owner layout")
        marker_inode = marker.lstat().st_ino
        self.env["NODE_RELINK_CAPS_AFTER_MOUNT"] = "nvidiactl"
        result = self.invoke("--bind")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.calls("mount"), "the injected layout change must occur during alias binding")
        self.assertTrue((self.root / "dev/nvidia-caps").is_symlink())
        self.assertEqual(before, [(self.root / "original-caps" / path.name).lstat().st_ino for path in paths])
        self.assertEqual(marker.read_text(), "new owner layout")
        self.assertEqual(marker.lstat().st_ino, marker_inode)
        self.assertFalse(self.caps_mutations())

    def test_changed_caps_major_revalidates_linked_layout_after_alias_bind(self):
        paths = self.create_current_caps()
        before = [path.lstat().st_ino for path in paths]
        owned = self.linked_caps_directory()
        self.env["NODE_CHANGE_CAPS_MAJOR_AFTER_MOUNT"] = "nvidiactl"
        self.env["NODE_NEW_CAPS_MAJOR"] = "241"
        result = self.invoke("--bind")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.calls("mount"), "the major change must occur during alias binding")
        self.assertIn("241 nvidia-caps", (self.root / "proc/devices").read_text())
        self.assertEqual(before, [(owned / path.name).lstat().st_ino for path in paths])
        self.assertFalse(self.caps_mutations())


    def test_unbind_caps_partial_failure_reports_only_removed_minors(self):
        paths = self.create_current_caps()
        self.env["NODE_RM_FAIL"] = "nvidia-cap2"
        result = self.invoke("--unbind-caps")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "1\n")
        self.assertFalse(paths[0].exists())
        self.assertTrue(paths[1].exists())
        self.assertTrue(paths[2].exists())
        self.assertEqual([Path(call[-1]).name for call in self.calls("rm")],
                         ["nvidia-cap1", "nvidia-cap2"])

    def test_restore_caps_recreates_only_requested_missing_paths(self):
        external = self.create_fake_char("nvidia-cap1", 241, 1)
        external_inode = external.lstat().st_ino
        extra, inode = self.unrelated_caps_link()
        unrelated_mount = self.create_fake_char("nvidia-cap9", 240, 9)
        (self.root / "mounts.json").write_text(json.dumps({unrelated_mount.name: str(unrelated_mount)}))
        result = self.invoke("--restore-caps", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        recreated = self.root / "dev/nvidia-caps/nvidia-cap2"
        self.assertEqual(self.fake_chars()[str(recreated)], "f0:2")
        self.assertEqual(external.lstat().st_ino, external_inode)
        self.assertEqual(self.fake_chars()[str(external)], "f1:1")
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap4323").exists())
        self.assertEqual(set(self.mounted()), {"nvidia-cap9"})
        self.assertFalse(self.calls("rm") + self.calls("mkdir") + self.calls("umount"))
        self.assertEqual([Path(call[-4]).name for call in self.calls("mknod")], ["nvidia-cap2"])
        self.assert_unrelated_link(extra, inode)

    def test_restore_caps_conflict_does_not_prevent_other_requested_restore(self):
        conflict = self.create_fake_char("nvidia-cap1", 241, 1)
        inode = conflict.lstat().st_ino
        result = self.invoke("--restore-caps", "1", "2")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(conflict.lstat().st_ino, inode)
        self.assertEqual(self.fake_chars()[str(conflict)], "f1:1")
        self.assertEqual(self.fake_chars()[str(self.root / "dev/nvidia-caps/nvidia-cap2")], "f0:2")
        self.assertFalse(self.calls("rm") + self.calls("mkdir"))
        self.assertEqual([Path(call[-4]).name for call in self.calls("mknod")], ["nvidia-cap2"])

    def test_restore_caps_stat_failure_still_restores_other_requested_paths(self):
        existing = self.create_fake_char("nvidia-cap1", 240, 1)
        inode = existing.lstat().st_ino
        self.env["NODE_STAT_ERROR"] = "nvidia-cap1"
        result = self.invoke("--restore-caps", "1", "2")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(existing.lstat().st_ino, inode)
        self.assertEqual(self.fake_chars()[str(self.root / "dev/nvidia-caps/nvidia-cap2")], "f0:2")
        self.assertFalse(self.calls("rm") + self.calls("mkdir"))

    def test_restore_caps_mknod_failure_still_restores_other_requested_paths(self):
        self.cap.unlink()
        self.env["NODE_MKNOD_FAIL"] = "nvidia-cap1"
        result = self.invoke("--restore-caps", "1", "2")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.cap.exists())
        self.assertEqual(self.fake_chars()[str(self.root / "dev/nvidia-caps/nvidia-cap2")], "f0:2")
        self.assertFalse(self.calls("rm") + self.calls("mkdir"))
        self.assertEqual([Path(call[-4]).name for call in self.calls("mknod")],
                         ["nvidia-cap1", "nvidia-cap2"])

    def test_restore_caps_accepts_existing_correct_nodes_links_and_mounts_read_only(self):
        paths = self.create_current_caps()
        owned = self.root / "retained-cap-nodes/nvidia-cap1"
        self.move_fake_char(paths[0], owned)
        paths[0].symlink_to(owned)
        (self.root / "mounts.json").write_text(json.dumps({paths[1].name: str(paths[1])}))
        before = [path.lstat().st_ino for path in paths]
        result = self.invoke("--restore-caps", "1", "2", "4323")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(before, [path.lstat().st_ino for path in paths])
        self.assertEqual(paths[0].readlink(), owned)
        self.assertEqual(set(self.mounted()), {"nvidia-cap2"})
        self.assertFalse(self.caps_mutations())

    def test_restore_caps_requires_registration_and_real_existing_directory(self):
        self.write_devices(None)
        result = self.invoke("--restore-caps", "2")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.caps_mutations())
        self.assertEqual(self.unselected(), self.original)

        self.write_devices(240)
        self.cap.unlink()
        directory = self.root / "dev/nvidia-caps"
        directory.rmdir()
        result = self.invoke("--restore-caps", "2")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(directory.exists())
        self.assertFalse(self.caps_mutations())

        owned = self.root / "retained-caps"
        owned.mkdir()
        marker = owned / "nvidia-cap2"
        marker.write_text("other owner")
        directory.symlink_to(owned)
        result = self.invoke("--restore-caps", "2")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(directory.is_symlink())
        self.assertEqual(marker.read_text(), "other owner")
        self.assertFalse(self.caps_mutations())

    def test_restore_caps_rejects_invalid_minor_arguments_before_mutation(self):
        for minors in ((), ("1", "1"), ("-1",), ("01",), ("0",), ("9",),
                       ("2", "--only", "1")):
            with self.subTest(minors=minors):
                result = self.invoke("--restore-caps", *minors)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.caps_mutations())
                self.assertEqual(self.unselected(), self.original)

    def test_partial_caps_removal_receipt_restores_only_owned_removed_node(self):
        external = self.create_fake_char("nvidia-cap1", 241, 1)
        removed = self.create_fake_char("nvidia-cap2", 240, 2)
        retained = self.create_fake_char("nvidia-cap4323", 240, 4323)
        external_inode, retained_inode = external.lstat().st_ino, retained.lstat().st_ino
        self.env["NODE_RM_FAIL"] = "nvidia-cap4323"
        failed = self.invoke("--unbind-caps")
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(failed.stdout, "2\n")
        self.assertFalse(removed.exists())
        self.assertEqual(external.lstat().st_ino, external_inode)
        self.assertEqual(retained.lstat().st_ino, retained_inode)
        rm_count = len(self.calls("rm"))

        self.env.pop("NODE_RM_FAIL")
        result = self.invoke("--restore-caps", *failed.stdout.splitlines())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.fake_chars()[str(removed)], "f0:2")
        self.assertEqual(external.lstat().st_ino, external_inode)
        self.assertEqual(retained.lstat().st_ino, retained_inode)
        self.assertEqual(len(self.calls("rm")), rm_count)
        self.assertEqual([Path(call[-4]).name for call in self.calls("mknod")], ["nvidia-cap2"])


if __name__ == "__main__":
    unittest.main()
