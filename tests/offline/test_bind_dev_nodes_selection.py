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
COMMAND = r'''
import json, os, subprocess, sys
from pathlib import Path
root = Path(os.environ["NODE_FIXTURE_ROOT"])
name, args = Path(sys.argv[0]).name, sys.argv[1:]
state = root / "mounts.json"
mounts = json.loads(state.read_text()) if state.exists() else {}
with (root / "commands.jsonl").open("a") as stream:
    stream.write(json.dumps([name, *args]) + "\n")
def path(value, write=False):
    result = Path(value)
    if not result.is_absolute() or not result.parent.resolve().is_relative_to(root):
        raise RuntimeError("path outside fixture")
    if write and (result.parent != root / "dev" or result.name.startswith("nvidia-rs-")):
        raise RuntimeError("unexpected device mutation")
    return result
def save():
    state.write_text(json.dumps(mounts))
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
        info = Path(mounts.get(target.name, str(target))).stat()
        print(f"{os.major(info.st_rdev):x}:{os.minor(info.st_rdev):x}")
        return 0
    if name == "mount":
        assert len(args) == 3 and args[0] == "--bind"
        source, target = path(args[1]), path(args[2], True)
        once = root / "failed-once"
        if target.name == os.environ.get("NODE_FAIL_ONCE") and not once.exists():
            once.touch()
            return 7
        mounts[target.name] = str(source)
        save()
        return 0
    if name == "umount":
        target = path(args[-1], True)
        if target.name not in mounts:
            return 32
        del mounts[target.name]
        save()
        return 0
    if name == "touch":
        path(args[-1], True).touch()
        return 0
    if name == "rm":
        for value in args:
            if not value.startswith("-"):
                path(value, True).unlink(missing_ok=True)
        return 0
    if name == "grep":
        assert path(args[-1]) == root / "proc/devices"
        return 0 if os.environ.get("NODE_NATIVE_MAJOR") == "1" else 1
    if name == "awk":
        assert path(args[-1]) == root / "proc/devices"
        print("240")
        return 0
    if name == "cat":
        sys.stdout.write(path(args[-1]).read_text())
        return 0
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
        for name in ("dev", "sys", "proc", "bin"):
            (self.root / name).mkdir()
        source = (ROOT / "tools/bind_dev_nodes.sh").read_text()
        for name in ("dev", "sys", "proc"):
            source = source.replace(f"/{name}/", f"{self.root}/{name}/")
        self.script = self.root / "bind.sh"
        self.script.write_text(source)
        for suffix in ("rmapi-ctl", "rmapi-gpu0", "rmapi-gpu1", "uvm"):
            (self.root / "dev" / ("nvidia-rs-" + suffix)).symlink_to("/dev/null")
        self.sentinel = self.root / "sentinel"
        self.sentinel.write_bytes(b"unselected content\n")
        self.ctl = self.root / "dev/nvidiactl"
        self.ctl.symlink_to(self.sentinel)
        caps = self.root / "dev/nvidia-caps"
        caps.mkdir()
        self.cap = caps / "nvidia-cap1"
        self.cap.symlink_to(self.sentinel)
        (self.root / "proc/devices").write_text("Character devices:\n240 nvidia-caps\n")
        command = self.root / "command.py"
        command.write_text(f"#!{sys.executable}\n" + COMMAND)
        command.chmod(0o755)
        for name in ("mountpoint", "stat", "mount", "umount", "touch", "rm",
                     "grep", "awk", "cat", "mkdir", "mknod", "rmdir"):
            (self.root / "bin" / name).symlink_to(command)
        self.env = dict(os.environ, PATH=str(self.root / "bin"), NODE_FIXTURE_ROOT=str(self.root),
                        NODE_REAL_MOUNTPOINT=self.mountpoint)
        self.env.pop("BASH_ENV", None)
        self.original = self.unselected()

    def unselected(self):
        return (self.ctl.lstat().st_ino, os.readlink(self.ctl),
                self.cap.lstat().st_ino, os.readlink(self.cap), self.sentinel.read_bytes())

    def mounted(self):
        state = self.root / "mounts.json"
        return json.loads(state.read_text()) if state.exists() else {}

    def run_helper(self, *aliases, mode="--bind"):
        return subprocess.run([self.bash, str(self.script), mode, "--only", *aliases],
                              env=self.env, capture_output=True, text=True, timeout=5)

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


if __name__ == "__main__":
    unittest.main()
