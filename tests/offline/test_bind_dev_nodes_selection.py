#!/usr/bin/env python3
"""Exercise the real alias helper without mounting or changing host devices."""
from __future__ import annotations

import ctypes
import ctypes.util
import errno
import fcntl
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
import fcntl, json, os, signal, stat, subprocess, sys, tempfile
from pathlib import Path
root = Path(os.environ["NODE_FIXTURE_ROOT"])
name, args = Path(sys.argv[0]).name, sys.argv[1:]
state = root / "mounts.json"
chars_file = root / "chars.json"
metadata_file = root / "metadata.json"
mount_ids_file = root / "mount-identities.json"
mounts = json.loads(state.read_text()) if state.exists() else {}
chars = json.loads(chars_file.read_text()) if chars_file.exists() else {}
metadata = json.loads(metadata_file.read_text()) if metadata_file.exists() else {}
mount_ids = json.loads(mount_ids_file.read_text()) if mount_ids_file.exists() else {}
with (root / "commands.jsonl").open("a") as stream:
    stream.write(json.dumps([name, *args]) + "\n")
def path(value, write=False):
    result = Path(os.path.abspath(value))
    if not result.is_relative_to(root) or not result.parent.resolve().is_relative_to(root):
        raise RuntimeError("path outside fixture")
    if write:
        caps_dir = root / "dev/nvidia-caps"
        if caps_dir.is_symlink() and result.is_relative_to(caps_dir):
            raise RuntimeError("write through linked capability directory")
        state_directories = (root / "run/nvdriver-dev-reload-caps", root / "run/nvidia-rs-dev-reload")
        allowed = result in state_directories or (
            result.parent in state_directories and
            (result.name == "lock" or result.name.startswith(".lock."))) or result.parent == root / "dev" or (
            result.parent == caps_dir and
            (result.name in ("nvidia-cap1", "nvidia-cap2", "nvidia-cap4323") or
             result.name.startswith(".nvdriver-caps."))) or (
            result.parent.parent == caps_dir and
            result.parent.name.startswith(".nvdriver-caps.") and result.name == "node")
        if not allowed or (result.parent == root / "dev" and result.name.startswith("nvidia-rs-")):
            raise RuntimeError("unexpected device mutation")
    return result
def flag(target):
    return Path(str(root / "char-flags") + str(target))
def mark_char(target):
    marker = flag(target)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
def attributes(target):
    resolved = target.resolve()
    info = target.stat()
    stored = metadata.get(str(resolved), {})
    # Ownership is an emulated OS boundary. The fixture runs unprivileged and
    # never chowns the host; directories and protocol locks model root-owned
    # production paths unless an explicit negative case overrides metadata.
    root_owned = stat.S_ISDIR(info.st_mode) or resolved.is_relative_to(root / "run")
    return {"rdev": chars.get(str(resolved), f"{os.major(info.st_rdev):x}:{os.minor(info.st_rdev):x}"),
            "device": info.st_dev, "inode": info.st_ino,
            "links": info.st_nlink,
            "mode": stored.get("mode", stat.S_IMODE(info.st_mode)),
            "uid": stored.get("uid", 0 if root_owned else info.st_uid),
            "gid": stored.get("gid", 0 if root_owned else info.st_gid)}
def save():
    state.write_text(json.dumps(mounts))
    chars_file.write_text(json.dumps(chars))
    metadata_file.write_text(json.dumps(metadata))
    mount_ids_file.write_text(json.dumps(mount_ids))
def update_inode_metadata(target, **changes):
    identity = (target.stat().st_dev, target.stat().st_ino)
    for candidate, values in metadata.items():
        entry = Path(candidate)
        if entry.exists() and (entry.stat().st_dev, entry.stat().st_ino) == identity:
            values.update(changes)
def remove_fake_entry(target):
    target.unlink(missing_ok=True)
    flag(target).unlink(missing_ok=True)
    chars.pop(str(target), None)
    metadata.pop(str(target), None)
def replace_cap_after_preflight():
    action = os.environ.get("NODE_CAP_CHANGE_AFTER_PREFLIGHT")
    once = root / "cap-preflight-changed"
    if not action or once.exists():
        return
    once.touch()
    target = root / "dev/nvidia-caps/nvidia-cap1"
    if action != "missing":
        # Retain the original inode so the ordinary replacement case is
        # deterministic on filesystems that immediately reuse inode numbers.
        old_inode = target.stat().st_ino
        target.rename(root / "preflight-retained-cap1")
        if action == "foreign-reused":
            (root / "preflight-reused-inode").write_text(str(old_inode))
    remove_fake_entry(target)
    if action != "missing":
        target.write_text("concurrent capability owner")
        chars[str(target)] = "f0:1" if action in ("current", "metadata") else "f1:1"
        metadata[str(target)] = {"mode": 0o400, "uid": 123, "gid": 456}
        mark_char(target)
        (root / "replacement-cap-inode").write_text(str(target.stat().st_ino))
    save()
def fail_stage(operation):
    marker = root / ("stage-failed-" + operation)
    if os.environ.get("NODE_STAGE_FAIL_ONCE") == operation and not marker.exists():
        marker.touch()
        return True
    return False
def change_major(major):
    devices = root / "proc/devices"
    devices.write_text("\n".join(
        str(major) + " nvidia-caps" if line.split()[1:] == ["nvidia-caps"] else line
        for line in devices.read_text().splitlines()) + "\n")
def after_cap_removal(target):
    action = os.environ.get("NODE_CHANGE_AFTER_FIRST_CAP_RM")
    if target.name != "nvidia-cap1" or not action:
        return
    replacement = root / "dev/nvidia-caps/nvidia-cap2"
    if action in ("device", "link"):
        retained = root / "retained-before-removal"
        replacement.rename(retained)
        chars[str(retained)] = chars.pop(str(replacement))
        metadata[str(retained)] = metadata.pop(str(replacement))
        flag(replacement).unlink()
        mark_char(retained)
        if action == "link":
            replacement.symlink_to(retained)
        else:
            replacement.touch()
            chars[str(replacement)] = "f1:2"
            metadata[str(replacement)] = {"mode": 0o444, "uid": 0, "gid": 0}
            mark_char(replacement)
    elif action == "mount":
        mounts[replacement.name] = str(replacement)
        mount_ids[replacement.name] = attributes(replacement)
    elif action == "major":
        change_major(241)
    else:
        raise RuntimeError("unknown removal injection")
    save()
def replace_caps_directory_before_pin():
    once = root / "caps-replaced-before-pin"
    if not os.environ.get("NODE_REPLACE_CAPS_BEFORE_PIN") or once.exists():
        return
    once.touch()
    directory = root / "dev/nvidia-caps"
    directory.rename(root / "original-caps-before-pin")
    directory.mkdir()
    for minor in (1, 2, 4323):
        target = directory / f"nvidia-cap{minor}"
        target.write_text("replacement directory owner")
        chars[str(target)] = f"f0:{minor:x}"
        metadata[str(target)] = {"mode": 0o400, "uid": 777, "gid": 888}
        mark_char(target)
    save()
def require_provision_locks():
    if not os.environ.get("NODE_REQUIRE_PROVISION_LOCKS"):
        return
    for namespace in ("nvdriver-dev-reload-caps", "nvidia-rs-dev-reload"):
        target = root / "run" / namespace / "lock"
        with target.open("r+") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            raise RuntimeError("provisioning mutation without both held transaction locks")
    with (root / "locked-mutations.jsonl").open("a") as stream:
        stream.write(json.dumps([name, *args]) + "\n")
def inject_lock_winner(target):
    action = os.environ.get("NODE_LOCK_PUBLISH_RACE")
    marker = root / "lock-publish-race"
    if action and not marker.exists():
        assert action in ("valid", "mode")
        target.write_text("concurrent lock owner")
        target.chmod(0o600 if action == "valid" else 0o644)
        marker.write_text(json.dumps({"path": str(target), "inode": target.stat().st_ino}))
def kill_lock_creator_after_publication(target):
    marker = root / "lock-creator-killed"
    if not os.environ.get("NODE_LOCK_CREATE_KILL") or marker.exists():
        return
    parent = os.getppid()
    assert str(root).encode() in Path(f"/proc/{parent}/cmdline").read_bytes(), "only kill this fixture's helper subprocess"
    info = target.stat()
    marker.write_text(json.dumps({"path": str(target), "inode": info.st_ino,
                                  "links": info.st_nlink, "mode": stat.S_IMODE(info.st_mode)}))
    # Kill the real Bash creation subshell so its traps cannot repair a broken
    # multi-link publication. This command also exits, settling inherited fds.
    os.kill(parent, signal.SIGKILL)
    os.kill(os.getpid(), signal.SIGKILL)
def run():
    if name == "python3":
        assert args == ["-"]
        directory = path(os.getcwd())
        assert directory in (root / "run/nvdriver-dev-reload-caps", root / "run/nvidia-rs-dev-reload")
        original_open = os.open
        def confined_open(value, flags, mode=0o777, *, dir_fd=None):
            assert value == "lock" and dir_fd is None
            target = path(value, True)
            inject_lock_winner(target)
            fd = original_open(value, flags, mode)
            kill_lock_creator_after_publication(target)
            return fd
        os.open = confined_open
        try:
            # Execute the production embedded Python, including its real
            # O_EXCL creation, permissions and existing-winner behavior.
            exec(compile(sys.stdin.read(), "<bind-lock-creation>", "exec"), {"__name__": "__main__"})
        finally:
            os.open = original_open
        return 0
    if name == "flock":
        assert len(args) == 2 and args[0] == "-n" and args[1].isdigit()
        fd = int(args[1])
        target = Path(os.readlink(f"/proc/self/fd/{fd}"))
        assert target.is_relative_to(root / "run") and target.name == "lock"
        change = os.environ.get("NODE_REPLACE_PROTOCOL_AT_FLOCK")
        once = root / "protocol-replaced-at-flock"
        if change and not once.exists():
            once.touch()
            if change == "lock":
                target.rename(target.with_name("old-lock"))
                target.touch(mode=0o600)
            elif change == "directory":
                directory = target.parent
                directory.rename(directory.with_name(directory.name + "-old"))
                directory.mkdir(mode=0o700)
                target.touch(mode=0o600)
            else:
                raise RuntimeError("unexpected protocol replacement")
        return subprocess.run([os.environ["NODE_REAL_FLOCK"], *args], pass_fds=(fd,)).returncode
    if name == "mountpoint":
        target = path(args[-1])
        if target.name == os.environ.get("NODE_MOUNTPOINT_ERROR"):
            return 1
        if target.is_symlink():
            return subprocess.run([os.environ["NODE_REAL_MOUNTPOINT"], *args]).returncode
        return 0 if target.name in mounts else 32
    if name == "stat":
        requested = Path(args[-1])
        parts = requested.relative_to(root / "proc").parts if requested.is_relative_to(root / "proc") else ()
        if len(parts) == 3 and parts[0].isdigit() and parts[1] == "fd" and parts[2].isdigit():
            # Read the actual inherited descriptor in the helper's process;
            # never substitute the pathname's identity for the opened file.
            target = Path("/proc") / Path(*parts)
            assert target.resolve().is_relative_to(root / "run")
        else:
            target = path(args[-1])
        if target.name == os.environ.get("NODE_STAT_ERROR"):
            return 1
        if "-c" in args and target.is_symlink():
            info = target.lstat()
            values = {"rdev": "0:0", "device": info.st_dev, "inode": info.st_ino,
                      "mode": stat.S_IMODE(info.st_mode), "uid": info.st_uid, "gid": info.st_gid,
                      "links": info.st_nlink}
        else:
            values = mount_ids.get(target.name)
            if values is None:
                values = attributes(Path(mounts.get(target.name, str(target))))
        reused = root / "preflight-reused-inode"
        if target.name == "nvidia-cap1" and reused.exists():
            values["inode"] = int(reused.read_text())
        major, minor = values["rdev"].split(":")
        fields = {"%t": major, "%T": minor, "%d": str(values["device"]),
                  "%i": str(values["inode"]), "%a": format(values["mode"], "o"),
                  "%u": str(values["uid"]), "%g": str(values["gid"]), "%h": str(values["links"])}
        formats = [arg for arg in args[:-1] if arg.startswith("%")]
        assert len(formats) == 1
        output = formats[0]
        for field, value in fields.items():
            output = output.replace(field, value)
        assert "%" not in output
        print(output)
        if target.name == "nvidia-cap4323" and formats[0].startswith("%t:%T"):
            replace_cap_after_preflight()
            if os.environ.get("NODE_CHANGE_MAJOR_AFTER_FINAL_AUDIT"):
                counter = root / "cap4323-stat-count"
                count = int(counter.read_text()) + 1 if counter.exists() else 1
                counter.write_text(str(count))
                # Existing correct nodes are read once in each of preflight,
                # reconciliation and final audit. Change only after the last.
                if count == 3:
                    change_major(241)
        once = root / "stat-relink-done"
        if target.name == os.environ.get("NODE_RELINK_CAPS_AFTER_STAT") and not once.exists():
            once.touch()
            caps_dir = root / "dev/nvidia-caps"
            assert caps_dir.is_symlink()
            alternate = path(os.environ["NODE_STAT_CAPS_TARGET"])
            caps_dir.unlink()
            caps_dir.symlink_to(alternate)
        return 0
    if name == "mount":
        require_provision_locks()
        assert len(args) == 3 and args[0] == "--bind"
        source, target = path(args[1]), path(args[2], True)
        once = root / "failed-once"
        if target.name == os.environ.get("NODE_FAIL_ONCE") and not once.exists():
            once.touch()
            return 7
        mounts[target.name] = str(source)
        mount_ids[target.name] = attributes(source)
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
            change_major(os.environ["NODE_NEW_CAPS_MAJOR"])
        return 0
    if name == "umount":
        require_provision_locks()
        target = path(args[-1], True)
        if target.name == os.environ.get("NODE_UMOUNT_FAIL"):
            if os.environ.get("NODE_CAP_CONFLICT_AT_UMOUNT_FAIL"):
                conflict = root / "dev/nvidia-caps/nvidia-cap2"
                assert not conflict.exists() and not conflict.is_symlink()
                conflict.write_text("concurrent capability owner")
                chars[str(conflict)] = "f1:2"
                metadata[str(conflict)] = {"mode": 0o444, "uid": 777, "gid": 888}
                mark_char(conflict)
                (root / "rollback-conflict-inode").write_text(str(conflict.stat().st_ino))
                save()
            if os.environ.get("NODE_ALIAS_CONFLICT_AT_UMOUNT_FAIL"):
                conflict = root / "dev/nvidia0"
                kind = os.environ["NODE_ALIAS_CONFLICT_AT_UMOUNT_FAIL"]
                assert kind in ("1", "character", "file", "empty-file")
                assert not conflict.exists() and not conflict.is_symlink()
                conflict.write_text("" if kind == "empty-file" else "concurrent alias owner")
                if kind in ("1", "character"):
                    chars[str(conflict)] = "f2:0"
                    metadata[str(conflict)] = {"mode": 0o600, "uid": 777, "gid": 888}
                    mark_char(conflict)
                if kind == "1":
                    mounts[conflict.name] = str(conflict)
                    mount_ids[conflict.name] = attributes(conflict)
                (root / "alias-conflict-inode").write_text(str(conflict.stat().st_ino))
                save()
            print("fixture: cannot unmount " + str(target), file=sys.stderr)
            return 7
        if target.name not in mounts:
            return 32
        del mounts[target.name]
        mount_ids.pop(target.name, None)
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
                if target.is_relative_to(root / "dev"):
                    require_provision_locks()
                if target.name == os.environ.get("NODE_RM_FAIL"):
                    print("fixture: cannot remove " + str(target) + ": Read-only file system", file=sys.stderr)
                    return 7
                try:
                    target.unlink(missing_ok="-f" in args or "--force" in args)
                except FileNotFoundError:
                    return 1
                flag(target).unlink(missing_ok=True)
                chars.pop(str(target), None)
                metadata.pop(str(target), None)
                after_cap_removal(target)
                if target.name == os.environ.get("NODE_RM_UNLINK_SIGNAL"):
                    save()
                    # Kill only this isolated command stub after its temporary
                    # unlink; the real helper must preserve Bash's status 137.
                    os.kill(os.getpid(), signal.SIGKILL)
        save()
        return 0
    if name == "mkdir":
        target = path(args[-1], True)
        assert target == root / "dev/nvidia-caps" or target in (
            root / "run/nvdriver-dev-reload-caps", root / "run/nvidia-rs-dev-reload")
        mode = int(args[args.index("-m") + 1], 8) if "-m" in args else 0o777
        target.mkdir(mode=mode, parents="-p" in args, exist_ok="-p" in args)
        return 0
    if name == "rmdir":
        target = path(args[-1], True)
        assert target == root / "dev/nvidia-caps" or target.name.startswith(".nvdriver-caps.")
        try:
            target.rmdir()
        except OSError:
            return 1
        return 0
    if name == "mktemp":
        if args == ["--", ".lock.XXXXXXXX"]:
            directory = path(os.getcwd())
            assert directory in (root / "run/nvdriver-dev-reload-caps", root / "run/nvidia-rs-dev-reload")
            assert not directory.is_symlink()
            # tempfile.mkstemp uses O_CREAT|O_EXCL and mode0600, exercising the
            # actual filesystem's default-ACL behavior without chmod repair.
            fd, created = tempfile.mkstemp(prefix=".lock.", dir=directory)
            os.close(fd)
            print(Path(created).name)
            return 0
        assert args == ["-d", "--", ".nvdriver-caps.XXXXXXXX"]
        directory = path(os.getcwd())
        assert directory == root / "dev/nvidia-caps" and not directory.is_symlink()
        if fail_stage("mktemp"):
            return 7
        stage = Path(tempfile.mkdtemp(prefix=".nvdriver-caps.", dir=directory))
        change = os.environ.get("NODE_CAPS_UNSAFE_AFTER_MKTEMP")
        if change:
            if change == "owner":
                metadata[str(directory)] = {"uid": 1234}
            elif change in ("writable", "stage-link"):
                directory.chmod(0o777)
                if change == "stage-link":
                    stage.rmdir()
                    stage.symlink_to(root / "stage-victim")
            else:
                raise RuntimeError("unexpected caps-directory injection")
            save()
        print(stage.name)
        return 0
    if name == "mknod":
        require_provision_locks()
        assert args[-3] == "c"
        target = path(args[-4], True)
        logical_name = "nvidia-cap" + args[-1] if target.name == "node" else target.name
        if logical_name == os.environ.get("NODE_MKNOD_FAIL") or (target.name == "node" and fail_stage("mknod")):
            return 7
        if target.exists() or target.is_symlink():
            return 1
        target.touch()
        chars[str(target)] = f"{int(args[-2]):x}:{int(args[-1]):x}"
        mode = int(args[args.index("-m") + 1], 8)
        metadata[str(target)] = {"mode": mode, "uid": 0, "gid": 0}
        target.chmod(mode)
        mark_char(target)
        save()
        return 0
    if name == "chmod":
        target = path(args[-1], True)
        if target.name == "node" and fail_stage("chmod"):
            return 7
        if target.name == "node" and (root / ("chowned-" + target.parent.name)).exists() and fail_stage("final-chmod"):
            return 7
        mode = int(args[0], 8)
        target.chmod(mode)
        update_inode_metadata(target, mode=mode)
        save()
        return 0
    if name == "chown":
        target = path(args[-1], True)
        assert args[:2] == ["--no-dereference", "--"]
        assert target.name == "node" or (target.parent == root / "dev" and
                                        (target.name == "nvidiactl" or target.name[6:].isdigit()))
        if (target.name == "node" and fail_stage("chown")) or target.name == os.environ.get("NODE_CHOWN_FAIL"):
            return 7
        current_mode = attributes(target)["mode"]
        if target.stat().st_nlink == 1:
            assert current_mode == 0, "a new node must be inaccessible while its owner is set"
        else:
            assert current_mode & ~0o444 == 0, "existing-node access must be narrowed before changing its owner"
        # GNU chown interprets bare numeric strings as account names first.
        ids = args[-2].split(":")
        uid, gid = map(int, ids)
        if os.environ.get("NODE_NUMERIC_ACCOUNT_COLLISION"):
            uid = uid + 1000 if not ids[0].startswith("+") else uid
            gid = gid + 1000 if not ids[1].startswith("+") else gid
        update_inode_metadata(target, uid=uid, gid=gid)
        (root / ("chowned-" + target.parent.name)).touch()
        save()
        return 0
    if name == "ln":
        if args[:2] == ["-T", "--"] and Path(args[-2]).name.startswith(".lock."):
            source, target = path(args[-2]), path(args[-1], True)
            assert source.parent == target.parent and target.name == "lock"
            assert target.parent in (root / "run/nvdriver-dev-reload-caps", root / "run/nvidia-rs-dev-reload")
            inject_lock_winner(target)
            try:
                os.link(source, target, follow_symlinks=False)
            except FileExistsError:
                return 1
            kill_lock_creator_after_publication(target)
            return 0
        pin = args[:3] == ["-P", "-T", "--"]
        assert pin or args[:2] == ["-T", "--"]
        source, target = path(args[-2]), path(args[-1], True)
        if pin:
            assert target.name == "node" and target.parent.name.startswith(".nvdriver-caps.")
            change = os.environ.get("NODE_REPLACE_BEFORE_PIN")
            if change:
                remove_fake_entry(source)
                if change == "link":
                    source.symlink_to(root / "sentinel")
                else:
                    source.write_text("foreign pin race")
                    chars[str(source)] = "f1:2"
                    metadata[str(source)] = {"mode": 0o444, "uid": 777, "gid": 888}
                    mark_char(source)
                save()
        else:
            assert source.name == "node" and source.parent.name.startswith(".nvdriver-caps.")
        if fail_stage("ln"):
            return 7
        if not pin and target.name == os.environ.get("NODE_CONFLICT_BEFORE_LN"):
            target.write_text("concurrent owner")
        try:
            os.link(source, target, follow_symlinks=False)
        except FileExistsError:
            return 1
        if not source.is_symlink():
            chars[str(target)] = chars[str(source)]
            metadata[str(target)] = metadata[str(source)].copy()
            mark_char(target)
        if not pin:
            with (root / "published.jsonl").open("a") as stream:
                stream.write(json.dumps({"target": str(target), **attributes(target)}) + "\n")
            if target.name == "nvidia-cap4323" and os.environ.get("NODE_DROP_CAP_AFTER_PUBLICATION"):
                remove_fake_entry(root / "dev/nvidia-caps" / os.environ["NODE_DROP_CAP_AFTER_PUBLICATION"])
        save()
        return 0
    if name in ("grep", "awk", "cat"):
        if name == "awk":
            replace_caps_directory_before_pin()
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
        self.flock = shutil.which("flock")
        if self.bash is None or self.mountpoint is None or self.flock is None or not stat.S_ISCHR(Path("/dev/null").stat().st_mode):
            self.skipTest("requires Bash, util-linux mountpoint/flock and /dev/null")
        # /tmp can be mounted without POSIX ACL support. Only the real-ACL
        # regression needs a temporary directory on the checkout filesystem.
        fixture_directory = Path.cwd() if self._testMethodName == "test_lock_creation_preserves_0600_under_a_real_default_acl" else None
        folder = tempfile.TemporaryDirectory(prefix="nv-alias-select-", dir=fixture_directory)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for name in ("dev", "sys", "proc", "run", "bin", "char-flags"):
            (self.root / name).mkdir()
        source = SOURCE.read_text()
        for name in ("dev", "sys", "proc", "run"):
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
                     "grep", "awk", "cat", "mkdir", "mknod", "rmdir", "mktemp",
                     "chmod", "chown", "ln", "flock", "python3"):
            (self.root / "bin" / name).symlink_to(command)
        self.env = dict(os.environ, PATH=str(self.root / "bin"), NODE_FIXTURE_ROOT=str(self.root),
                        NODE_REAL_MOUNTPOINT=self.mountpoint,
                        NODE_REAL_FLOCK=self.flock,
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
            '            if builtin [ -e "$2" ]; then\n'
            '                local node_predicate_path\n'
            '                node_predicate_path=$("$NODE_REAL_READLINK" -f -- "$2")\n'
            '                case "$node_predicate_path" in "$NODE_FIXTURE_ROOT"/*)\n'
            '                if builtin [ -e "$NODE_FIXTURE_ROOT/char-flags$node_predicate_path" ]; then\n'
            '                    builtin [ "$1" = "-c" ]; return "$?"\n'
            '                fi\n'
            '                esac\n'
            '            fi\n'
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

    def invoke(self, *arguments, pass_fds=(), timeout=20):
        if self.env.get("NODE_NATIVE_MAJOR") == "1":
            self.write_devices(240, native=True)
        return subprocess.run([self.bash, str(self.script), *arguments],
                              env=self.env, capture_output=True, text=True, timeout=timeout, pass_fds=pass_fds)

    def run_helper(self, *aliases, mode="--bind"):
        return self.invoke(mode, "--only", *aliases)

    def calls(self, name):
        log = self.root / "commands.jsonl"
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [row for row in rows if row[0] == name]

    def device_calls(self, name):
        # Private /run lock creation/removal is allowed before device checks.
        # Keep it in the raw command log, separate from device-side assertions.
        return [row for row in self.calls(name)
                if any(arg.startswith(str(self.root / "dev") + "/") or
                       arg.startswith(("./nvidia-cap", ".nvdriver-caps.")) for arg in row[1:])]

    def fake_chars(self):
        state = self.root / "chars.json"
        return json.loads(state.read_text()) if state.exists() else {}

    def fake_metadata(self):
        state = self.root / "metadata.json"
        return json.loads(state.read_text()) if state.exists() else {}

    def set_fake_metadata(self, path, **values):
        metadata = self.fake_metadata()
        metadata.setdefault(str(path.resolve()), {}).update(values)
        (self.root / "metadata.json").write_text(json.dumps(metadata))

    def create_fake_char(self, name, major, minor, *, mode=None, uid=0, gid=0, directory=None):
        target = (directory or self.root / "dev/nvidia-caps") / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        target.touch()
        resolved = target.resolve()
        if mode is None:
            mode = 0o400 if minor in (1, 4323) else 0o444
        target.chmod(mode)
        chars = self.fake_chars()
        chars[str(resolved)] = f"{major:x}:{minor:x}"
        (self.root / "chars.json").write_text(json.dumps(chars))
        metadata = self.fake_metadata()
        metadata[str(resolved)] = {"mode": mode, "uid": uid, "gid": gid}
        (self.root / "metadata.json").write_text(json.dumps(metadata))
        marker = Path(str(self.root / "char-flags") + str(resolved))
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        return target

    def forget_fake_char(self, target):
        resolved = target.resolve()
        chars = self.fake_chars()
        chars.pop(str(resolved), None)
        (self.root / "chars.json").write_text(json.dumps(chars))
        metadata = self.fake_metadata()
        metadata.pop(str(resolved), None)
        (self.root / "metadata.json").write_text(json.dumps(metadata))
        Path(str(self.root / "char-flags") + str(resolved)).unlink(missing_ok=True)
        target.unlink(missing_ok=True)

    def move_fake_char(self, target, destination):
        old = str(target.resolve())
        chars = self.fake_chars()
        destination.parent.mkdir(parents=True, exist_ok=True)
        target.rename(destination)
        chars[str(destination)] = chars.pop(old)
        (self.root / "chars.json").write_text(json.dumps(chars))
        metadata = self.fake_metadata()
        metadata[str(destination)] = metadata.pop(old)
        (self.root / "metadata.json").write_text(json.dumps(metadata))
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
        metadata = self.fake_metadata()
        for path in list(chars):
            if Path(path).parent == directory:
                replacement = str(owned / Path(path).name)
                chars[replacement] = chars.pop(path)
                metadata[replacement] = metadata.pop(path)
                Path(str(self.root / "char-flags") + path).unlink(missing_ok=True)
                marker = Path(str(self.root / "char-flags") + replacement)
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
        (self.root / "chars.json").write_text(json.dumps(chars))
        (self.root / "metadata.json").write_text(json.dumps(metadata))
        return owned

    def create_current_caps(self, major=240):
        return [self.create_fake_char(f"nvidia-cap{minor}", major, minor)
                for minor in (1, 2, 4323)]

    def caps_mutations(self):
        return [call for name in ("rm", "mknod", "mkdir", "rmdir", "umount", "mount",
                                  "mktemp", "chmod", "chown", "ln")
                for call in self.calls(name)
                if any(str(self.root / "dev/nvidia-caps") in arg or
                       arg.startswith(("./nvidia-cap", ".nvdriver-caps.")) for arg in call[1:])]

    def final_caps_removals(self):
        return [call for call in self.calls("rm")
                if Path(call[-1]).name in ("nvidia-cap1", "nvidia-cap2", "nvidia-cap4323")]

    def receipt(self, minor, *, mode=None, uid=0, gid=0):
        directory = (self.root / "dev/nvidia-caps").stat()
        if mode is None:
            mode = 0o400 if minor in (1, 4323) else 0o444
        return f"{minor}:{mode:04o}:{uid}:{gid}:{directory.st_dev}:{directory.st_ino}"

    def caps_directory_id(self):
        directory = (self.root / "dev/nvidia-caps").stat()
        return f"{directory.st_dev}:{directory.st_ino}"

    def published(self):
        log = self.root / "published.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def assert_no_staging_left(self):
        self.assertEqual(list((self.root / "dev/nvidia-caps").glob(".nvdriver-caps.*")), [])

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

    def set_native_policy(self, params):
        self.write_devices(None, native=True)
        target = self.root / "proc/driver/nvidia/params"
        target.parent.mkdir(parents=True, exist_ok=True)
        if params is None:
            target.unlink(missing_ok=True)
        else:
            target.write_text(params)

    def test_native_policy_configured_new_node_preserves_existing(self):
        self.set_native_policy("DeviceFileUID: 1000\nDeviceFileGID: 44\nDeviceFileMode: 432\n")
        existing = self.create_fake_char("nvidia0", 195, 0, mode=0o600, uid=42, gid=43,
                                         directory=self.root / "dev")
        self.env["NODE_NUMERIC_ACCOUNT_COLLISION"] = "1"
        result = self.run_helper("nvidiactl", "nvidia0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.fake_metadata()[str(self.ctl)], {"mode": 0o660, "uid": 1000, "gid": 44})
        self.assertEqual(self.fake_metadata()[str(existing)], {"mode": 0o600, "uid": 42, "gid": 43})
        self.assertTrue(all(str(existing) not in call for call in
                            self.calls("mknod") + self.calls("chown") + self.calls("chmod")))
        self.assertEqual(self.calls("mknod")[0][2], "0000")

    def test_native_policy_gpu_node_uses_same_policy(self):
        self.set_native_policy("DeviceFileUID: 1\nDeviceFileGID: 2\nDeviceFileMode: 511\n")
        result = self.run_helper("nvidia0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.fake_metadata()[str(self.root / "dev/nvidia0")],
                         {"mode": 0o666, "uid": 1, "gid": 2})

    def test_native_policy_rejects_invalid_and_sentinel_values_without_mutation(self):
        invalid = ("DeviceFileUID: 1000\nDeviceFileGID: 44\n",
                   "DeviceFileUID: 4294967296\nDeviceFileGID: 0\nDeviceFileMode: 438\n",
                   "DeviceFileUID: 4294967295\nDeviceFileGID: 0\nDeviceFileMode: 432\n",
                   "DeviceFileUID: 0\nDeviceFileGID: 4294967295\nDeviceFileMode: 432\n")
        for params in invalid:
            with self.subTest(params=params):
                self.set_native_policy(params)
                result = self.run_helper("nvidiactl")
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.calls("mknod") + self.calls("rm") +
                                 self.calls("chown") + self.calls("chmod"))
                self.assertTrue(self.ctl.is_symlink())

    def test_native_policy_invalid_params_do_not_block_selective_uvm(self):
        self.set_native_policy("DeviceFileUID: broken\n")
        result = self.run_helper("nvidia-uvm")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(self.mounted()), {"nvidia-uvm"})

    def test_native_policy_chown_failure_removes_new_node_but_restores_other_alias(self):
        self.set_native_policy("DeviceFileUID: 1000\nDeviceFileGID: 44\nDeviceFileMode: 432\n")
        self.env["NODE_CHOWN_FAIL"] = "nvidiactl"
        result = self.run_helper("nvidiactl", "nvidia-uvm")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.ctl.exists() or self.ctl.is_symlink())
        self.assertNotIn(str(self.ctl), self.fake_metadata())
        self.assertFalse(any(str(self.ctl) in call for call in self.calls("chmod")))
        self.assertEqual(set(self.mounted()), {"nvidia-uvm"})

    def test_native_policy_absent_defaults_to_root_only(self):
        self.set_native_policy(None)
        result = self.run_helper("nvidiactl")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.fake_metadata()[str(self.ctl)], {"mode": 0o600, "uid": 0, "gid": 0})
        self.assertIn("0:0/0600", result.stderr)

    def test_native_policy_zero_and_0666_preserve_stricter_existing_nodes(self):
        existing = self.create_fake_char("nvidia0", 195, 0, mode=0o600, uid=42, gid=43,
                                         directory=self.root / "dev")
        for mode, expected in ((0, 0o600), (438, 0o666)):
            with self.subTest(mode=mode):
                self.set_native_policy(f"DeviceFileUID: 0\nDeviceFileGID: 0\nDeviceFileMode: {mode}\n")
                result = self.run_helper("nvidiactl", "nvidia0")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.fake_metadata()[str(self.ctl)], {"mode": expected, "uid": 0, "gid": 0})
                self.assertEqual(self.fake_metadata()[str(existing)], {"mode": 0o600, "uid": 42, "gid": 43})
                self.forget_fake_char(self.ctl)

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
        # Reconciliation can launch over 150 Python command doubles per call.
        # Allow slower CI runners a bounded fixture-only deadline; keep all
        # publication and idempotence assertions and the other tests unchanged.
        extra, inode = self.unrelated_caps_link()
        for major in (240, 241):
            self.write_devices(major)
            result = self.invoke("--reconcile-caps", timeout=60)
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
        result = self.invoke("--reconcile-caps", timeout=60)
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
        self.assertFalse(self.device_calls("rm") + self.calls("mknod") + self.caps_mutations())

    def test_missing_selected_uvm_aborts_before_gpu_changes(self):
        (self.root / "dev/nvidia-rs-uvm").unlink()
        result = self.run_helper("nvidia0", "nvidia-uvm")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.mounted(), {})
        self.assertFalse(self.calls("mount") + self.device_calls("rm") + self.calls("mknod"))
        self.assertEqual(self.unselected(), self.original)

    def test_modeset_compat_link_allows_selected_bind(self):
        modules = self.root / "sys/module"
        (modules / "nvidia_rs_modeset").mkdir(parents=True)
        (modules / "nvidia_modeset").symlink_to("nvidia_rs_modeset")
        result = self.run_helper("nvidia-modeset")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(self.mounted()), {"nvidia-modeset"})

    def test_foreign_modeset_link_refuses_selected_bind(self):
        modules = self.root / "sys/module"
        (modules / "other").mkdir(parents=True)
        (modules / "nvidia_modeset").symlink_to("other")
        result = self.run_helper("nvidia-modeset")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.calls("mount"))

    def test_stock_modeset_refuses_selection_before_gpu_changes(self):
        (self.root / "sys/module/nvidia_modeset").mkdir(parents=True)
        result = self.run_helper("nvidia0", "nvidia-modeset")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.mounted(), {})
        self.assertFalse(self.calls("mount") + self.device_calls("rm") + self.calls("mknod"))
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
        removal_count = len(self.device_calls("rm"))
        self.write_devices(None)
        for mode in ("--reconcile-caps", "--unbind-caps"):
            with self.subTest(mode=mode):
                result = self.invoke(mode)
                if mode == "--reconcile-caps":
                    self.assertEqual(result.returncode, 0, result.stderr)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")
                self.assertEqual(before, [path.lstat().st_ino for path in paths])
                self.assertEqual(len(self.device_calls("rm")), removal_count)
                self.assert_unrelated_link(extra, inode)

    def test_no_caps_major_does_not_create_a_directory(self):
        self.cap.unlink()
        (self.root / "dev/nvidia-caps").rmdir()
        self.write_devices(None)
        result = self.invoke("--reconcile-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "dev/nvidia-caps").exists())
        self.assertFalse(self.caps_mutations() + self.calls("mknod"))
        self.assertTrue(self.ctl.is_symlink())
        self.assertEqual(self.ctl.lstat().st_ino, self.original[0])

    def test_full_bind_also_reconciles_caps(self):
        modules = self.root / "sys/module"
        (modules / "nvidia_rs_modeset").mkdir(parents=True)
        (modules / "nvidia_modeset").symlink_to("nvidia_rs_modeset")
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
                          ("--unbind", "--unbind-caps"),
                          ("--unbind", "--expect-directory", self.caps_directory_id()),
                          ("--unbind-caps", "--only-removed"),
                          ("--restore-caps", "--only-removed", self.receipt(2)),
                          ("--reconcile-caps", "--only-removed", "--only-removed"),
                          ("--reconcile-caps", self.receipt(2), "--only-removed"),
                          ("--check-layout", "--only", "nvidia0"),
                          ("--check-layout", "nvidia0"),
                          ("--check-recovery", "--only", "nvidia0"),
                          ("--check-recovery", "nvidia0"),
                          ("--check-recovery", "--check-recovery")):
            with self.subTest(arguments=arguments):
                result = self.invoke(*arguments)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.device_calls("rm") + self.device_calls("mkdir") + self.calls("mount") + self.calls("mknod"))
                self.assertEqual(self.unselected(), self.original)
                self.assertFalse((self.root / "commands.jsonl").exists(), "invalid argv must precede coordination I/O too")

    def test_caps_unreadable_device_table_fails_before_mutation(self):
        (self.root / "proc/devices").unlink()
        for mode in ("--reconcile-caps", "--unbind-caps"):
            with self.subTest(mode=mode):
                result = self.invoke(mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertFalse(self.device_calls("rm") + self.caps_mutations() + self.calls("mknod"))
                self.assertEqual(self.unselected(), self.original)


    def test_unbind_caps_foreign_major_or_minor_refuses_whole_cleanup(self):
        extra, inode = self.unrelated_caps_link()
        matching = self.create_fake_char("nvidia-cap1", 240, 1)
        wrong_major = self.create_fake_char("nvidia-cap2", 241, 2)
        wrong_minor = self.create_fake_char("nvidia-cap4323", 240, 7)
        unrelated = self.create_fake_char("nvidia-cap9", 240, 9)
        directory = self.root / "dev/nvidia-caps/unrelated-directory"
        directory.mkdir()
        preserved = {path: path.lstat().st_ino for path in (matching, wrong_major, wrong_minor, unrelated, directory)}
        result = self.invoke("--unbind-caps")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.device_calls("rm"))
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
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.device_calls("rm"))
        self.assertTrue(self.cap.is_symlink())
        self.assertEqual(self.cap.lstat().st_ino, cap_inode)
        self.assertTrue((self.root / "dev/nvidia-caps/nvidia-cap2").exists())
        self.assertTrue((self.root / "dev/nvidia-caps/nvidia-cap4323").exists())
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
        self.assertFalse(self.device_calls("rm") + self.calls("umount"))
        self.assertEqual(self.fake_chars(), before)
        self.assertTrue(all(Path(path).exists() for path in before))

    def test_unbind_caps_mounted_regular_file_aborts_before_any_removal(self):
        self.create_fake_char("nvidia-cap1", 240, 1)
        self.create_fake_char("nvidia-cap4323", 240, 4323)
        target = self.root / "dev/nvidia-caps/nvidia-cap2"
        target.write_text("foreign regular file")
        (self.root / "mounts.json").write_text(json.dumps({target.name: str(target)}))
        before = self.fake_chars()
        result = self.invoke("--unbind-caps")
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.device_calls("rm") + self.calls("umount"))
        self.assertEqual(self.fake_chars(), before)
        self.assertEqual(target.read_text(), "foreign regular file")

    def test_unbind_caps_unmounted_regular_file_is_preserved(self):
        self.create_fake_char("nvidia-cap1", 240, 1)
        target = self.root / "dev/nvidia-caps/nvidia-cap2"
        target.write_text("foreign regular file")
        result = self.invoke("--unbind-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_text(), "foreign regular file")
        self.assertFalse(self.calls("umount"))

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
                self.assertFalse(self.device_calls("rm") + self.calls("umount"))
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
                self.assertFalse(self.device_calls("rm") + self.device_calls("mkdir") + self.calls("mknod"))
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
        self.assertFalse(self.device_calls("rm") + self.calls("mknod") + self.device_calls("mkdir"))

    def test_full_unbind_preserves_caps_with_different_device_identity(self):
        extra, inode = self.unrelated_caps_link()
        matching = self.create_fake_char("nvidia-cap1", 240, 1)
        foreign = self.create_fake_char("nvidia-cap2", 241, 2)
        foreign_inode = foreign.lstat().st_ino
        result = self.invoke("--unbind")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertTrue(matching.exists())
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
                self.assertFalse(self.device_calls("rm") + self.calls("mount") + self.calls("mknod"))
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
                    self.assertFalse(self.device_calls("rm") + self.caps_mutations() +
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
                self.assertFalse(self.device_calls("rm") + self.calls("mount") + self.calls("mknod"))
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
        self.assertFalse(self.device_calls("rm") + self.calls("mount") + self.calls("mknod") + self.calls("umount"))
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
                self.assertFalse(self.device_calls("rm") + self.calls("mount") + self.calls("mknod"))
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


    def test_unbind_caps_killed_rm_preserves_ambiguity_and_prior_receipts(self):
        paths = self.create_current_caps()
        self.create_fake_char("nvidia-cap2", 240, 2, mode=0o400, uid=123, gid=456)
        receipt = self.receipt(1)
        self.env["NODE_RM_UNLINK_SIGNAL"] = "nvidia-cap2"
        result = self.invoke("--unbind-caps")
        self.assertEqual(result.returncode, 137, result.stderr)
        self.assertEqual(result.stdout, receipt + "\n")
        self.assertFalse(paths[0].exists())
        self.assertFalse(paths[1].exists())
        self.assertTrue(paths[2].exists())
        self.assertEqual([Path(call[-1]).name for call in self.final_caps_removals()],
                         ["nvidia-cap1", "nvidia-cap2"])

    def test_unbind_caps_failed_receipt_delivery_is_an_uncertain_completion(self):
        paths = self.create_current_caps()
        receipt = self.receipt(1)
        with Path(self.env["BASH_ENV"]).open("a") as stream:
            stream.write(r'''
printf() {
    if [[ "$#" -eq 2 && "$1" == '%s\n' && "$2" == 2:* ]]; then
        return 1
    fi
    builtin printf "$@"
}
''')
        result = self.invoke("--unbind-caps")
        self.assertEqual(result.returncode, 128, result.stderr)
        self.assertEqual(result.stdout, receipt + "\n")
        self.assertIn("receipt could not be delivered", result.stderr)
        self.assertFalse(paths[0].exists())
        self.assertFalse(paths[1].exists())
        self.assertTrue(paths[2].exists())

    def test_unbind_caps_partial_failure_reports_only_removed_minors(self):
        paths = self.create_current_caps()
        receipt = self.receipt(1)
        self.env["NODE_RM_FAIL"] = "nvidia-cap2"
        result = self.invoke("--unbind-caps")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, receipt + "\n")
        self.assertFalse(paths[0].exists())
        self.assertTrue(paths[1].exists())
        self.assertTrue(paths[2].exists())
        self.assertEqual([Path(call[-1]).name for call in self.device_calls("rm")],
                         ["nvidia-cap1", "nvidia-cap2"])

    def test_restore_caps_recreates_only_requested_missing_paths(self):
        external = self.create_fake_char("nvidia-cap1", 241, 1)
        external_inode = external.lstat().st_ino
        extra, inode = self.unrelated_caps_link()
        unrelated_mount = self.create_fake_char("nvidia-cap9", 240, 9)
        (self.root / "mounts.json").write_text(json.dumps({unrelated_mount.name: str(unrelated_mount)}))
        result = self.invoke("--restore-caps", self.receipt(2))
        self.assertEqual(result.returncode, 0, result.stderr)
        recreated = self.root / "dev/nvidia-caps/nvidia-cap2"
        self.assertEqual(self.fake_chars()[str(recreated)], "f0:2")
        self.assertEqual(external.lstat().st_ino, external_inode)
        self.assertEqual(self.fake_chars()[str(external)], "f1:1")
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap4323").exists())
        self.assertEqual(set(self.mounted()), {"nvidia-cap9"})
        self.assertFalse(self.final_caps_removals() + self.device_calls("mkdir") + self.calls("umount"))
        self.assertEqual([Path(call[-1]).name for call in self.device_calls("ln")], ["nvidia-cap2"])
        self.assert_no_staging_left()
        self.assert_unrelated_link(extra, inode)

    def test_restore_caps_conflict_does_not_prevent_other_requested_restore(self):
        conflict = self.create_fake_char("nvidia-cap1", 241, 1)
        inode = conflict.lstat().st_ino
        result = self.invoke("--restore-caps", self.receipt(1), self.receipt(2))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(conflict.lstat().st_ino, inode)
        self.assertEqual(self.fake_chars()[str(conflict)], "f1:1")
        self.assertEqual(self.fake_chars()[str(self.root / "dev/nvidia-caps/nvidia-cap2")], "f0:2")
        self.assertFalse(self.final_caps_removals() + self.device_calls("mkdir"))
        self.assertEqual([Path(call[-1]).name for call in self.device_calls("ln")], ["nvidia-cap2"])

    def test_restore_caps_stat_failure_still_restores_other_requested_paths(self):
        existing = self.create_fake_char("nvidia-cap1", 240, 1)
        inode = existing.lstat().st_ino
        self.env["NODE_STAT_ERROR"] = "nvidia-cap1"
        result = self.invoke("--restore-caps", self.receipt(1), self.receipt(2))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(existing.lstat().st_ino, inode)
        self.assertEqual(self.fake_chars()[str(self.root / "dev/nvidia-caps/nvidia-cap2")], "f0:2")
        self.assertFalse(self.final_caps_removals() + self.device_calls("mkdir"))

    def test_restore_caps_mknod_failure_still_restores_other_requested_paths(self):
        self.cap.unlink()
        self.env["NODE_MKNOD_FAIL"] = "nvidia-cap1"
        result = self.invoke("--restore-caps", self.receipt(1), self.receipt(2))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.cap.exists())
        self.assertEqual(self.fake_chars()[str(self.root / "dev/nvidia-caps/nvidia-cap2")], "f0:2")
        self.assertFalse(self.final_caps_removals() + self.device_calls("mkdir"))
        self.assertEqual([call[-1] for call in self.calls("mknod")], ["1", "2"])
        self.assertEqual([Path(call[-1]).name for call in self.device_calls("ln")], ["nvidia-cap2"])
        self.assert_no_staging_left()

    def test_restore_caps_accepts_existing_correct_nodes_links_and_mounts_read_only(self):
        paths = self.create_current_caps()
        owned = self.root / "retained-cap-nodes/nvidia-cap1"
        self.move_fake_char(paths[0], owned)
        paths[0].symlink_to(owned)
        (self.root / "mounts.json").write_text(json.dumps({paths[1].name: str(paths[1])}))
        before = [path.lstat().st_ino for path in paths]
        result = self.invoke("--restore-caps", *(self.receipt(minor) for minor in (1, 2, 4323)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(before, [path.lstat().st_ino for path in paths])
        self.assertEqual(paths[0].readlink(), owned)
        self.assertEqual(set(self.mounted()), {"nvidia-cap2"})
        self.assertFalse(self.caps_mutations())

    def test_restore_caps_requires_registration_and_real_existing_directory(self):
        receipt = self.receipt(2)
        self.write_devices(None)
        result = self.invoke("--restore-caps", receipt)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.caps_mutations())
        self.assertEqual(self.unselected(), self.original)

        self.write_devices(240)
        self.cap.unlink()
        directory = self.root / "dev/nvidia-caps"
        directory.rmdir()
        result = self.invoke("--restore-caps", receipt)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(directory.exists())
        self.assertFalse(self.caps_mutations())

        owned = self.root / "retained-caps"
        owned.mkdir()
        marker = owned / "nvidia-cap2"
        marker.write_text("other owner")
        directory.symlink_to(owned)
        result = self.invoke("--restore-caps", receipt)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(directory.is_symlink())
        self.assertEqual(marker.read_text(), "other owner")
        self.assertFalse(self.caps_mutations())

    def test_restore_caps_rejects_invalid_receipts_before_io(self):
        receipt = self.receipt(1)
        pieces = receipt.split(":")
        invalid = [(), ("1",), ("-1",), ("01",), ("0",), ("9",),
                   (receipt, receipt), (receipt, "--only", "1"),
                   (receipt, self.receipt(2) + ":extra"),
                   (receipt, ":".join(["2", *pieces[1:-1], str(int(pieces[-1]) + 1)]))]
        for index, values in ((0, ("01", "-1", "9")),
                              (1, ("400", "00400", "0888", "-400")),
                              (2, ("-1", "01", "4294967295")),
                              (3, ("-1", "00", "4294967295")),
                              (4, ("-1", "01", "18446744073709551616")),
                              (5, ("0", "01", "-1", "18446744073709551616"))):
            for value in values:
                altered = pieces.copy()
                altered[index] = value
                invalid.append((":".join(altered),))
        for prefix in (("--restore-caps",), ("--reconcile-caps",),
                       ("--reconcile-caps", "--only-removed")):
            for receipts in invalid:
                if prefix[0] == "--reconcile-caps" and not receipts:
                    continue
                with self.subTest(prefix=prefix, receipts=receipts):
                    result = self.invoke(*prefix, *receipts)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(self.caps_mutations())
                    self.assertFalse((self.root / "commands.jsonl").exists(), "arguments must be checked before filesystem or device-table commands")
                    self.assertEqual(self.unselected(), self.original)

    def test_partial_caps_removal_receipt_restores_only_owned_removed_node(self):
        self.cap.unlink()
        external = self.create_fake_char("nvidia-cap9", 241, 9)
        removed = self.create_fake_char("nvidia-cap2", 240, 2)
        retained = self.create_fake_char("nvidia-cap4323", 240, 4323)
        external_inode, retained_inode = external.lstat().st_ino, retained.lstat().st_ino
        receipt = self.receipt(2)
        self.env["NODE_RM_FAIL"] = "nvidia-cap4323"
        failed = self.invoke("--unbind-caps")
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(failed.stdout, receipt + "\n")
        self.assertFalse(removed.exists())
        self.assertEqual(external.lstat().st_ino, external_inode)
        self.assertEqual(retained.lstat().st_ino, retained_inode)
        rm_count = len(self.final_caps_removals())

        self.env.pop("NODE_RM_FAIL")
        result = self.invoke("--restore-caps", *failed.stdout.splitlines())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.fake_chars()[str(removed)], "f0:2")
        self.assertEqual(external.lstat().st_ino, external_inode)
        self.assertEqual(retained.lstat().st_ino, retained_inode)
        self.assertEqual(len(self.final_caps_removals()), rm_count)
        self.assertEqual([Path(call[-1]).name for call in self.device_calls("ln")], ["nvidia-cap2"])
        self.assert_no_staging_left()

    def test_full_bind_enforces_nvidia_caps_modes(self):
        self.cap.unlink()
        result = self.invoke("--bind")
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = {"nvidia-cap1": 0o400, "nvidia-cap2": 0o444, "nvidia-cap4323": 0o400}
        published = self.published()
        self.assertEqual({Path(item["target"]).name: item["mode"] for item in published}, expected)
        self.assertTrue(all(item["uid"] == item["gid"] == 0 for item in published))
        self.assert_no_staging_left()

    def test_reconcile_caps_applies_policy_before_publishing_new_nodes(self):
        with Path(self.env["BASH_ENV"]).open("a") as stream:
            stream.write("\numask 077\n")
        result = self.invoke("--reconcile-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = {"nvidia-cap1": 0o400, "nvidia-cap2": 0o444, "nvidia-cap4323": 0o400}
        published = self.published()
        self.assertEqual({Path(item["target"]).name: item["mode"] for item in published}, expected)
        self.assertTrue(all(item["uid"] == item["gid"] == 0 for item in published))
        for call in self.calls("mknod"):
            self.assertEqual(int(call[call.index("-m") + 1], 8), 0)
            self.assertEqual(Path(call[-4]).name, "node")
        self.assertEqual(len(self.calls("chown")), 3)
        self.assert_no_staging_left()

    def test_receipts_restore_original_owners_and_only_policy_allowed_permissions(self):
        originals = {1: (0o640, 120, 220), 2: (0o600, 121, 221), 4323: (0o100, 122, 222)}
        for minor, (mode, uid, gid) in originals.items():
            self.create_fake_char(f"nvidia-cap{minor}", 240, minor, mode=mode, uid=uid, gid=gid)
        expected_receipts = [self.receipt(minor, mode=mode, uid=uid, gid=gid)
                             for minor, (mode, uid, gid) in originals.items()]
        removed = self.invoke("--unbind-caps")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(removed.stdout.splitlines(), expected_receipts)
        self.write_devices(241)
        result = self.invoke("--restore-caps", *removed.stdout.splitlines())
        self.assertEqual(result.returncode, 0, result.stderr)
        for minor, (mode, uid, gid) in originals.items():
            target = self.root / "dev/nvidia-caps" / f"nvidia-cap{minor}"
            policy = 0o444 if minor == 2 else 0o400
            self.assertEqual(self.fake_metadata()[str(target)], {"mode": mode & policy, "uid": uid, "gid": gid})
            self.assertEqual(self.fake_chars()[str(target)], f"f1:{minor:x}")
        self.assertEqual([item["mode"] for item in self.published()], [0o400, 0o400, 0])
        self.assert_no_staging_left()

    def test_restore_receipt_refuses_a_replacement_directory(self):
        receipt = self.receipt(2)
        directory = self.root / "dev/nvidia-caps"
        original = self.root / "retired-caps"
        directory.rename(original)
        directory.mkdir()
        self.assertNotEqual(directory.stat().st_ino, original.stat().st_ino)
        result = self.invoke("--restore-caps", receipt)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(directory.iterdir()), [])
        self.assertTrue((original / "nvidia-cap1").is_symlink())
        self.assertFalse(self.caps_mutations())

    def test_restore_existing_metadata_accepts_stricter_permissions_and_rejects_conflicts(self):
        receipt = self.receipt(2)
        for mode, uid, gid, success in ((0o400, 0, 0, True), (0, 0, 0, True),
                                        (0o644, 0, 0, False), (0o444, 1, 0, False),
                                        (0o444, 0, 1, False)):
            with self.subTest(mode=oct(mode), uid=uid, gid=gid):
                target = self.create_fake_char("nvidia-cap2", 240, 2, mode=mode, uid=uid, gid=gid)
                inode = target.stat().st_ino
                result = self.invoke("--restore-caps", receipt)
                self.assertEqual(result.returncode == 0, success, result.stderr)
                self.assertEqual(target.stat().st_ino, inode)
                self.assertEqual(self.fake_metadata()[str(target)], {"mode": mode, "uid": uid, "gid": gid})
                self.assertFalse(self.caps_mutations())

    def test_receipt_ownership_uses_numeric_ids_for_create_and_repair(self):
        self.env["NODE_NUMERIC_ACCOUNT_COLLISION"] = "1"
        receipt = self.receipt(2, mode=0o400, uid=123, gid=456)
        result = self.invoke("--restore-caps", receipt)
        self.assertEqual(result.returncode, 0, result.stderr)
        target = self.root / "dev/nvidia-caps/nvidia-cap2"
        self.assertEqual(self.fake_metadata()[str(target)],
                         {"mode": 0o400, "uid": 123, "gid": 456})
        self.create_current_caps()
        target = self.create_fake_char("nvidia-cap2", 240, 2, mode=0o666)
        result = self.invoke("--reconcile-caps", receipt)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.fake_metadata()[str(target)],
                         {"mode": 0o400, "uid": 123, "gid": 456})

    def test_restore_reports_failed_cleanup_after_publication(self):
        self.env["NODE_RM_FAIL"] = "node"
        result = self.invoke("--restore-caps", self.receipt(2))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not clean capability staging entry", result.stderr)
        self.assertTrue((self.root / "dev/nvidia-caps/nvidia-cap2").exists())
        self.assertTrue(list((self.root / "dev/nvidia-caps").glob(".nvdriver-caps.*/node")))

    def test_reconcile_reports_failed_cleanup_after_metadata_repair(self):
        self.create_current_caps()
        target = self.create_fake_char("nvidia-cap2", 240, 2, mode=0o666)
        self.env["NODE_RM_FAIL"] = "node"
        result = self.invoke("--reconcile-caps", self.receipt(2, mode=0o400, uid=123, gid=456))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not clean capability staging entry", result.stderr)
        self.assertEqual(self.fake_metadata()[str(target)],
                         {"mode": 0o400, "uid": 123, "gid": 456})
        self.assertEqual(target.stat().st_nlink, 2)

    def test_restore_staging_failures_leave_target_absent_and_allow_retry(self):
        receipt = self.receipt(2, mode=0o640, uid=123, gid=456)
        target = self.root / "dev/nvidia-caps/nvidia-cap2"
        for operation in ("mktemp", "mknod", "chown", "chmod", "ln"):
            with self.subTest(operation=operation):
                self.env["NODE_STAGE_FAIL_ONCE"] = operation
                before = len(self.published())
                failed = self.invoke("--restore-caps", receipt)
                self.assertNotEqual(failed.returncode, 0)
                self.assertFalse(target.exists() or target.is_symlink())
                self.assertEqual(len(self.published()), before)
                self.assert_no_staging_left()
                retry = self.invoke("--restore-caps", receipt)
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertEqual(self.fake_metadata()[str(target)], {"mode": 0o440, "uid": 123, "gid": 456})
                self.assertEqual(len(self.published()), before + 1)
                self.assert_no_staging_left()
                self.forget_fake_char(target)
        self.assertFalse(self.final_caps_removals())

    def test_restore_publication_never_overwrites_a_concurrent_target(self):
        self.env["NODE_CONFLICT_BEFORE_LN"] = "nvidia-cap2"
        result = self.invoke("--restore-caps", self.receipt(2))
        self.assertNotEqual(result.returncode, 0)
        target = self.root / "dev/nvidia-caps/nvidia-cap2"
        self.assertEqual(target.read_text(), "concurrent owner")
        self.assertNotIn(str(target), self.fake_chars())
        self.assertFalse(self.published())
        self.assertFalse(self.final_caps_removals())
        self.assert_no_staging_left()

    def test_unbind_rechecks_second_node_and_registration_before_removal(self):
        for change in ("device", "link", "mount", "major"):
            with self.subTest(change=change):
                self.write_devices(240)
                (self.root / "mounts.json").write_text("{}")
                (self.root / "mount-identities.json").write_text("{}")
                paths = self.create_current_caps()
                receipt = self.receipt(1)
                before = len(self.final_caps_removals())
                self.env["NODE_CHANGE_AFTER_FIRST_CAP_RM"] = change
                result = self.invoke("--unbind-caps")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, receipt + "\n")
                self.assertFalse(paths[0].exists())
                self.assertTrue(paths[1].exists())
                self.assertTrue(paths[2].exists())
                self.assertEqual([Path(call[-1]).name for call in self.final_caps_removals()[before:]], ["nvidia-cap1"])

    def test_unbind_refuses_matching_live_capability_symlink_before_any_removal(self):
        paths = self.create_current_caps()
        retained = self.root / "retained-live-cap2"
        self.move_fake_char(paths[1], retained)
        paths[1].symlink_to(retained)
        before = [path.lstat().st_ino for path in paths]
        result = self.invoke("--unbind-caps")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertEqual(before, [path.lstat().st_ino for path in paths])
        self.assertEqual(paths[1].readlink(), retained)
        self.assertFalse(self.caps_mutations())

    def test_full_unbind_reports_unowned_remaining_nodes_without_registration(self):
        paths = self.create_current_caps()
        before = [path.lstat().st_ino for path in paths]
        self.write_devices(None)
        result = self.invoke("--unbind")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertEqual(before, [path.lstat().st_ino for path in paths])
        self.assertFalse(self.caps_mutations())

    def test_same_device_number_with_new_source_inode_forces_alias_rebind(self):
        source = self.create_fake_char("nvidia-rs-rmapi-gpu0", 10, 1, directory=self.root / "dev")
        first_inode = source.stat().st_ino
        first = self.run_helper("nvidia0")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(json.loads((self.root / "mount-identities.json").read_text())["nvidia0"]["inode"], first_inode)
        self.move_fake_char(source, self.root / "previous-source-node")
        source = self.create_fake_char("nvidia-rs-rmapi-gpu0", 10, 1, directory=self.root / "dev")
        self.assertNotEqual(first_inode, source.stat().st_ino)
        result = self.run_helper("nvidia0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([Path(call[-1]).name for call in self.calls("mount")], ["nvidia0", "nvidia0"])
        self.assertEqual([Path(call[-1]).name for call in self.calls("umount")], ["nvidia0"])
        self.assertEqual(json.loads((self.root / "mount-identities.json").read_text())["nvidia0"]["inode"], source.stat().st_ino)
        self.assertEqual(self.unselected(), self.original)

    def test_linked_directory_switch_cannot_mix_successful_node_inspections(self):
        self.create_current_caps()
        for minor in (2, 4323):
            self.create_fake_char(f"nvidia-cap{minor}", 241, minor)
        original = self.linked_caps_directory()
        alternate = self.root / "alternate-caps"
        for minor in (1, 2, 4323):
            self.create_fake_char(f"nvidia-cap{minor}", 241 if minor == 1 else 240, minor, directory=alternate)
        before = {path: path.stat().st_ino for directory in (original, alternate) for path in directory.iterdir()}
        self.env["NODE_RELINK_CAPS_AFTER_STAT"] = "nvidia-cap1"
        self.env["NODE_STAT_CAPS_TARGET"] = str(alternate)
        result = self.invoke("--bind")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.root / "stat-relink-done").exists(), "must change links between node inspections")
        self.assertEqual((self.root / "dev/nvidia-caps").readlink(), alternate)
        self.assertEqual(before, {path: path.stat().st_ino for path in before})
        self.assertFalse(self.calls("mount") + self.device_calls("rm") + self.calls("mknod"))
        self.assertEqual(self.ctl.lstat().st_ino, self.original[0])

    def test_check_layout_is_read_only_and_independent_of_registration_and_driver(self):
        (self.root / "dev/nvidia-rs-rmapi-ctl").unlink()
        (self.root / "proc/devices").unlink()
        (self.root / "sys/module/nvidia").mkdir(parents=True)
        result = self.invoke("--check-layout")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.calls("awk") + self.calls("grep") + self.calls("cat"))
        self.assertFalse(self.caps_mutations())
        self.assertEqual(self.unselected(), self.original)

    def test_check_layout_refuses_nonretirable_managed_paths_and_inspection_errors(self):
        self.cap.unlink()
        for layout in ("directory", "character-link", "mounted", "inspection-error"):
            with self.subTest(layout=layout):
                (self.root / "mounts.json").write_text("{}")
                self.env.pop("NODE_MOUNTPOINT_ERROR", None)
                target = self.create_fake_char("nvidia-cap1", 240, 1)
                if layout == "directory":
                    self.forget_fake_char(target)
                    target.mkdir()
                elif layout == "character-link":
                    retained = self.root / "layout-retained-cap1"
                    self.move_fake_char(target, retained)
                    target.symlink_to(retained)
                elif layout == "mounted":
                    (self.root / "mounts.json").write_text(json.dumps({target.name: str(target)}))
                else:
                    self.env["NODE_MOUNTPOINT_ERROR"] = target.name
                inode = target.lstat().st_ino
                result = self.invoke("--check-layout")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(target.lstat().st_ino, inode)
                self.assertFalse(self.caps_mutations())
                if target.is_dir():
                    target.rmdir()
                elif target.is_symlink():
                    target.unlink()
                else:
                    self.forget_fake_char(target)

    def test_check_layout_accepts_absent_directory_and_rejects_links_or_non_directory(self):
        directory = self.root / "dev/nvidia-caps"
        retained = self.root / "layout-retained-directory"
        directory.rename(retained)
        result = self.invoke("--check-layout")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(directory.exists())
        directory.symlink_to(retained)
        result = self.invoke("--check-layout")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(directory.is_symlink())
        directory.unlink()
        directory.write_text("keep non-directory")
        result = self.invoke("--check-layout")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(directory.read_text(), "keep non-directory")
        self.assertFalse(self.caps_mutations())


    def test_reconcile_rechecks_a_node_removed_after_preflight(self):
        self.create_current_caps()
        self.env["NODE_CAP_CHANGE_AFTER_PREFLIGHT"] = "missing"
        result = self.invoke("--reconcile-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.cap.exists())
        self.assertEqual(self.fake_chars()[str(self.cap)], "f0:1")
        self.assertEqual([call[-1] for call in self.calls("mknod")], ["1"])

    def test_reconcile_leaves_a_new_current_node_untouched_after_preflight(self):
        self.create_current_caps()
        self.create_fake_char("nvidia-cap1", 239, 1)
        self.env["NODE_CAP_CHANGE_AFTER_PREFLIGHT"] = "current"
        result = self.invoke("--reconcile-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.cap.read_text(), "concurrent capability owner")
        self.assertEqual(self.cap.stat().st_ino, int((self.root / "replacement-cap-inode").read_text()))
        self.assertEqual(self.fake_metadata()[str(self.cap)], {"mode": 0o400, "uid": 123, "gid": 456})
        self.assertFalse(self.final_caps_removals() + self.calls("mknod"))

    def test_reconcile_preserves_a_foreign_replacement_after_preflight(self):
        self.create_current_caps()
        self.env["NODE_CAP_CHANGE_AFTER_PREFLIGHT"] = "foreign"
        result = self.invoke("--reconcile-caps")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.cap.read_text(), "concurrent capability owner")
        self.assertEqual(self.fake_chars()[str(self.cap)], "f1:1")
        self.assertFalse(self.final_caps_removals() + self.calls("mknod"))

    def test_reconcile_rejects_foreign_device_even_with_reused_inode(self):
        self.create_current_caps()
        self.env["NODE_CAP_CHANGE_AFTER_PREFLIGHT"] = "foreign-reused"
        result = self.invoke("--reconcile-caps")
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.cap.read_text(), "concurrent capability owner")
        self.assertEqual(self.fake_chars()[str(self.cap)], "f1:1")
        self.assertFalse(self.final_caps_removals() + self.calls("mknod"))

    def test_reconcile_does_not_restrict_replacement_after_preflight(self):
        self.create_current_caps()
        self.env["NODE_CAP_CHANGE_AFTER_PREFLIGHT"] = "metadata"
        receipt = self.receipt(1, mode=0o400, uid=321, gid=654)
        result = self.invoke("--reconcile-caps", receipt)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.cap.read_text(), "concurrent capability owner")
        self.assertEqual(self.fake_metadata()[str(self.cap)], {"mode": 0o400, "uid": 123, "gid": 456})
        self.assertFalse(self.caps_mutations())

    def test_reconcile_final_check_detects_a_node_lost_during_publication(self):
        self.cap.unlink()
        self.env["NODE_DROP_CAP_AFTER_PUBLICATION"] = "nvidia-cap1"
        result = self.invoke("--reconcile-caps")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.cap.exists())
        self.assertTrue((self.root / "dev/nvidia-caps/nvidia-cap2").exists())
        self.assertTrue((self.root / "dev/nvidia-caps/nvidia-cap4323").exists())
        self.assert_no_staging_left()

    def test_reconcile_rereads_registration_after_the_final_node_audit(self):
        paths = self.create_current_caps()
        inodes = [path.stat().st_ino for path in paths]
        self.env["NODE_CHANGE_MAJOR_AFTER_FINAL_AUDIT"] = "1"
        result = self.invoke("--reconcile-caps")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("241 nvidia-caps", (self.root / "proc/devices").read_text())
        self.assertEqual([path.stat().st_ino for path in paths], inodes)
        self.assertFalse(self.caps_mutations())

    def test_reconcile_receipts_preserve_restrictions_across_a_major_change(self):
        extra, inode = self.unrelated_caps_link()
        attributes = ((1, 0o400, 123, 456), (2, 0o400, 1001, 1002), (4323, 0, 321, 654))
        for minor, mode, uid, gid in attributes:
            self.create_fake_char(f"nvidia-cap{minor}", 240, minor, mode=mode, uid=uid, gid=gid)
        removed = self.invoke("--unbind-caps")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.write_devices(241)
        restored = self.invoke("--reconcile-caps", *removed.stdout.splitlines())
        self.assertEqual(restored.returncode, 0, restored.stderr)
        for minor, mode, uid, gid in attributes:
            target = self.root / "dev/nvidia-caps" / f"nvidia-cap{minor}"
            self.assertEqual(self.fake_chars()[str(target)], f"f1:{minor:x}")
            self.assertEqual(self.fake_metadata()[str(target)], {"mode": mode, "uid": uid, "gid": gid})
        self.assertEqual([entry["mode"] for entry in self.published()], [0o400, 0o400, 0])
        self.assert_unrelated_link(extra, inode)
        self.assert_no_staging_left()

    def test_reconcile_receipt_restricts_a_current_node_without_replacing_it(self):
        self.create_current_caps()
        target = self.create_fake_char("nvidia-cap2", 240, 2, mode=0o666)
        inode = target.stat().st_ino
        receipt = self.receipt(2, mode=0o400, uid=123, gid=456)
        result = self.invoke("--reconcile-caps", receipt)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.stat().st_ino, inode)
        self.assertEqual(self.fake_metadata()[str(target)], {"mode": 0o400, "uid": 123, "gid": 456})
        self.assertFalse(self.final_caps_removals() + self.calls("mknod"))
        self.assertEqual(len([call for call in self.device_calls("ln") if "-P" in call]), 1)
        self.assert_no_staging_left()

    def test_reconcile_receipt_preserves_even_stricter_current_permissions(self):
        self.create_current_caps()
        target = self.create_fake_char("nvidia-cap2", 240, 2, mode=0, uid=0, gid=0)
        inode = target.stat().st_ino
        result = self.invoke("--reconcile-caps", self.receipt(2, mode=0o400, uid=123, gid=456))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.stat().st_ino, inode)
        self.assertEqual(self.fake_metadata()[str(target)], {"mode": 0, "uid": 123, "gid": 456})
        self.assertFalse(self.final_caps_removals() + self.calls("mknod"))
        self.assert_no_staging_left()

    def test_reconcile_owner_repair_does_not_need_a_post_chown_chmod(self):
        self.create_current_caps()
        target = self.create_fake_char("nvidia-cap2", 240, 2, mode=0o666)
        inode = target.stat().st_ino
        self.env["NODE_STAGE_FAIL_ONCE"] = "final-chmod"
        result = self.invoke("--reconcile-caps", self.receipt(2, mode=0o400, uid=123, gid=456))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "stage-failed-final-chmod").exists())
        self.assertEqual(target.stat().st_ino, inode)
        self.assertEqual(self.fake_metadata()[str(target)], {"mode": 0o400, "uid": 123, "gid": 456})
        node_modes = [call[1] for call in self.calls("chmod") if Path(call[-1]).name == "node"]
        self.assertEqual(node_modes, ["0400"])
        self.assert_no_staging_left()

    def test_reconcile_receipt_conflict_has_no_default_fallback(self):
        self.cap.unlink()
        target = self.create_fake_char("nvidia-cap2", 241, 2, mode=0o444, uid=777, gid=888)
        inode = target.stat().st_ino
        result = self.invoke("--reconcile-caps", self.receipt(2, mode=0o400, uid=123, gid=456))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(target.stat().st_ino, inode)
        self.assertEqual(self.fake_metadata()[str(target)], {"mode": 0o444, "uid": 777, "gid": 888})
        self.assertEqual(self.fake_chars()[str(target)], "f1:2")
        self.assertFalse(self.cap.exists())
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap4323").exists())
        self.assertFalse(self.caps_mutations())

    def test_reconcile_receipt_directory_mismatch_precedes_default_creation(self):
        receipt = self.receipt(2, mode=0o400, uid=123, gid=456)
        directory = self.root / "dev/nvidia-caps"
        directory.rename(self.root / "original-caps")
        directory.mkdir()
        result = self.invoke("--reconcile-caps", receipt)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(directory.iterdir()), [])
        self.assertFalse(self.caps_mutations())

    def test_reconcile_receipt_requires_a_current_registration(self):
        paths = self.create_current_caps()
        inodes = [path.stat().st_ino for path in paths]
        receipt = self.receipt(2, mode=0o400, uid=123, gid=456)
        self.write_devices(None)
        result = self.invoke("--reconcile-caps", receipt)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([path.stat().st_ino for path in paths], inodes)
        self.assertFalse(self.caps_mutations())

    def test_reconcile_receipt_refuses_to_restrict_a_symlink_target(self):
        paths = self.create_current_caps()
        external = self.root / "external-cap2"
        self.move_fake_char(paths[1], external)
        paths[1].symlink_to(external)
        inode = external.stat().st_ino
        result = self.invoke("--reconcile-caps", self.receipt(2, mode=0o400, uid=123, gid=456))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(external.stat().st_ino, inode)
        self.assertEqual(self.fake_metadata()[str(external)], {"mode": 0o444, "uid": 0, "gid": 0})
        self.assertEqual(paths[1].readlink(), external)
        self.assertFalse(self.caps_mutations())

    def test_reconcile_receipt_refuses_to_restrict_a_mount(self):
        paths = self.create_current_caps()
        (self.root / "mounts.json").write_text(json.dumps({paths[1].name: str(paths[1])}))
        result = self.invoke("--reconcile-caps", self.receipt(2, mode=0o400, uid=123, gid=456))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.fake_metadata()[str(paths[1])], {"mode": 0o444, "uid": 0, "gid": 0})
        self.assertFalse(self.caps_mutations())

    def test_reconcile_pin_race_preserves_a_foreign_node_or_link(self):
        for replacement in ("device", "link"):
            with self.subTest(replacement=replacement):
                self.create_current_caps()
                target = self.create_fake_char("nvidia-cap2", 240, 2, mode=0o666)
                self.env["NODE_REPLACE_BEFORE_PIN"] = replacement
                result = self.invoke("--reconcile-caps", self.receipt(2, mode=0o400, uid=123, gid=456))
                self.assertNotEqual(result.returncode, 0)
                if replacement == "device":
                    self.assertEqual(target.read_text(), "foreign pin race")
                    self.assertEqual(self.fake_chars()[str(target)], "f1:2")
                    self.assertEqual(self.fake_metadata()[str(target)], {"mode": 0o444, "uid": 777, "gid": 888})
                else:
                    self.assertEqual(target.readlink(), self.sentinel)
                    self.assertEqual(self.sentinel.read_bytes(), b"unselected content\n")
                self.assertFalse(self.final_caps_removals() + self.calls("mknod"))
                self.assert_no_staging_left()

    def test_reconcile_metadata_failure_keeps_the_inode_and_can_retry(self):
        for operation in ("ln", "chmod", "chown"):
            with self.subTest(operation=operation):
                self.create_current_caps()
                target = self.create_fake_char("nvidia-cap2", 240, 2, mode=0o666)
                inode = target.stat().st_ino
                receipt = self.receipt(2, mode=0o400, uid=123, gid=456)
                self.env["NODE_STAGE_FAIL_ONCE"] = operation
                failed = self.invoke("--reconcile-caps", receipt)
                self.assertNotEqual(failed.returncode, 0)
                self.assertEqual(target.stat().st_ino, inode)
                self.assert_no_staging_left()
                self.env.pop("NODE_STAGE_FAIL_ONCE")
                retry = self.invoke("--reconcile-caps", receipt)
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertEqual(target.stat().st_ino, inode)
                values = self.fake_metadata()[str(target)]
                self.assertEqual((values["uid"], values["gid"]), (123, 456))
                self.assertEqual(values["mode"], 0o400, "retry must recover intended read access, not accept its own transient 0000")
                self.assertFalse(self.final_caps_removals() + self.calls("mknod"))
                self.assert_no_staging_left()

    def test_unbind_without_registration_refuses_a_broken_canonical_link(self):
        self.cap.unlink()
        self.cap.symlink_to(self.root / "unavailable-capability")
        inode = self.cap.lstat().st_ino
        self.write_devices(None)
        result = self.invoke("--unbind-caps")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.cap.lstat().st_ino, inode)
        self.assertFalse(self.caps_mutations())

    def test_unbind_foreign_final_member_prevents_all_removals(self):
        paths = self.create_current_caps()
        self.create_fake_char("nvidia-cap4323", 240, 7)
        inodes = [path.stat().st_ino for path in paths]
        result = self.invoke("--unbind-caps")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertEqual([path.stat().st_ino for path in paths], inodes)
        self.assertFalse(self.caps_mutations())

    def test_unbind_expected_directory_emits_only_matching_receipts(self):
        paths = self.create_current_caps()
        expected = self.caps_directory_id()
        result = self.invoke("--unbind-caps", "--expect-directory", expected)
        self.assertEqual(result.returncode, 0, result.stderr)
        receipts = result.stdout.splitlines()
        self.assertEqual([entry.split(":")[0] for entry in receipts], ["1", "2", "4323"])
        self.assertTrue(all(":".join(entry.split(":")[-2:]) == expected for entry in receipts))
        self.assertTrue(all(not path.exists() for path in paths))
        self.assertEqual(self.ctl.lstat().st_ino, self.original[0])
        self.assertEqual(self.mounted(), {})

    def test_unbind_expected_directory_rejects_replacement_before_pin(self):
        paths = self.create_current_caps()
        original_inodes = [path.stat().st_ino for path in paths]
        expected = self.caps_directory_id()
        self.env["NODE_REPLACE_CAPS_BEFORE_PIN"] = "1"
        result = self.invoke("--unbind-caps", "--expect-directory", expected)
        self.assertTrue((self.root / "caps-replaced-before-pin").exists(), result.stderr)
        self.assertNotEqual(self.caps_directory_id(), expected)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("replacement capability directory", result.stderr)
        self.assertFalse(self.caps_mutations())
        self.assertEqual([path.read_text() for path in paths], ["replacement directory owner"] * 3)
        retained = self.root / "original-caps-before-pin"
        self.assertEqual([(retained / path.name).stat().st_ino for path in paths], original_inodes)

    def test_unbind_expected_directory_refuses_a_missing_directory(self):
        expected = self.caps_directory_id()
        self.cap.unlink()
        (self.root / "dev/nvidia-caps").rmdir()
        result = self.invoke("--unbind-caps", "--expect-directory", expected)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertFalse((self.root / "dev/nvidia-caps").exists())
        self.assertFalse(self.caps_mutations())

    def test_unbind_expected_directory_validates_all_arguments_before_io(self):
        invalid = (("--expect-directory",), ("--expect-directory", ""),
                   ("--wrong-option", "1:2"), ("--expect-directory", "1:2", "extra"),
                   ("--expect-directory", "1:2", "--expect-directory", "1:2"))
        invalid += tuple(("--expect-directory", value) for value in (
            "1", "1:0", "-1:2", "1:-2", "01:2", "1:02", "1:2:3", "1:2\n",
            "18446744073709551616:2", "1:18446744073709551616", "1:$(touch pwned)"))
        for arguments in invalid:
            with self.subTest(arguments=arguments):
                result = self.invoke("--unbind-caps", *arguments)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse((self.root / "commands.jsonl").exists())
                self.assertEqual(self.unselected(), self.original)
                self.assertFalse((self.root / "pwned").exists())

    def test_only_removed_empty_reconcile_preserves_present_and_absent_layouts(self):
        result = self.invoke("--reconcile-caps", "--only-removed")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.unselected(), self.original)
        self.assertFalse((self.root / "commands.jsonl").exists())
        directory = self.root / "dev/nvidia-caps"
        retained = self.root / "caps-not-selected"
        directory.rename(retained)
        (self.root / "proc/devices").unlink()
        result = self.invoke("--reconcile-caps", "--only-removed")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(directory.exists())
        self.assertTrue((retained / "nvidia-cap1").is_symlink())
        self.assertFalse((self.root / "commands.jsonl").exists())

    def test_only_removed_reconcile_preserves_unselected_links_and_absent_nodes(self):
        receipt = self.receipt(2, mode=0o400, uid=123, gid=456)
        self.write_devices(241)
        result = self.invoke("--reconcile-caps", "--only-removed", receipt)
        self.assertEqual(result.returncode, 0, result.stderr)
        target = self.root / "dev/nvidia-caps/nvidia-cap2"
        self.assertEqual(self.fake_chars()[str(target)], "f1:2")
        self.assertEqual(self.fake_metadata()[str(target)], {"mode": 0o400, "uid": 123, "gid": 456})
        self.assertEqual(self.unselected(), self.original)
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap4323").exists())
        self.assertEqual([Path(entry["target"]).name for entry in self.published()], ["nvidia-cap2"])
        inspected = [Path(call[-1]).name for call in self.calls("stat")]
        self.assertNotIn("nvidia-cap1", inspected)
        self.assertNotIn("nvidia-cap4323", inspected)

    def test_only_removed_reconcile_restricts_selected_metadata_and_preserves_foreign_nodes(self):
        foreign = self.create_fake_char("nvidia-cap1", 250, 7, mode=0o200, uid=777, gid=888)
        foreign_inode = foreign.stat().st_ino
        target = self.create_fake_char("nvidia-cap2", 241, 2, mode=0o666)
        target_inode = target.stat().st_ino
        receipt = self.receipt(2, mode=0o400, uid=123, gid=456)
        self.write_devices(241)
        result = self.invoke("--reconcile-caps", "--only-removed", receipt)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.stat().st_ino, target_inode)
        self.assertEqual(self.fake_metadata()[str(target)], {"mode": 0o400, "uid": 123, "gid": 456})
        self.assertEqual(foreign.stat().st_ino, foreign_inode)
        self.assertEqual(self.fake_chars()[str(foreign)], "fa:7")
        self.assertEqual(self.fake_metadata()[str(foreign)], {"mode": 0o200, "uid": 777, "gid": 888})
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap4323").exists())
        self.assertFalse(self.final_caps_removals() + self.calls("mknod"))

    def test_only_removed_partial_failure_and_retry_keep_the_same_scope(self):
        receipts = (self.receipt(2, mode=0o400, uid=123, gid=456), self.receipt(4323, mode=0))
        self.write_devices(241)
        self.env["NODE_MKNOD_FAIL"] = "nvidia-cap4323"
        result = self.invoke("--reconcile-caps", "--only-removed", *receipts)
        self.assertNotEqual(result.returncode, 0)
        target = self.root / "dev/nvidia-caps/nvidia-cap2"
        first_inode = target.stat().st_ino
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap4323").exists())
        self.assertEqual(self.unselected(), self.original)
        self.env.pop("NODE_MKNOD_FAIL")
        result = self.invoke("--reconcile-caps", "--only-removed", *receipts)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.stat().st_ino, first_inode)
        self.assertEqual(self.fake_metadata()[str(target)], {"mode": 0o400, "uid": 123, "gid": 456})
        other = self.root / "dev/nvidia-caps/nvidia-cap4323"
        self.assertEqual(self.fake_metadata()[str(other)]["mode"], 0)
        self.assertEqual(self.unselected(), self.original)
        self.assertEqual([Path(entry["target"]).name for entry in self.published()], ["nvidia-cap2", "nvidia-cap4323"])

    def test_full_unbind_caps_refusal_keeps_working_aliases_mounted(self):
        self.create_current_caps()
        self.create_fake_char("nvidia-cap2", 241, 2)
        result = self.run_helper("nvidia0", "nvidia-uvm")
        self.assertEqual(result.returncode, 0, result.stderr)
        mounted = self.mounted()
        identities = [(self.root / "dev" / name).stat().st_ino for name in mounted]
        (self.root / "commands.jsonl").unlink()
        result = self.invoke("--unbind")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.mounted(), mounted)
        self.assertEqual([(self.root / "dev" / name).stat().st_ino for name in mounted], identities)
        self.assertFalse(self.calls("umount") + self.device_calls("rm"))
        self.assertEqual(self.fake_chars()[str(self.root / "dev/nvidia-caps/nvidia-cap2")], "f1:2")

    def test_full_unbind_caps_inspection_failures_precede_alias_unmount(self):
        paths = self.create_current_caps()
        identities = [path.stat().st_ino for path in paths]
        result = self.run_helper("nvidia0")
        self.assertEqual(result.returncode, 0, result.stderr)
        mounted = self.mounted()
        for variable in ("NODE_STAT_ERROR", "NODE_MOUNTPOINT_ERROR"):
            with self.subTest(variable=variable):
                (self.root / "commands.jsonl").unlink(missing_ok=True)
                self.env[variable] = "nvidia-cap2"
                result = self.invoke("--unbind")
                self.env.pop(variable)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.mounted(), mounted)
                self.assertEqual([path.stat().st_ino for path in paths], identities)
                self.assertFalse(self.calls("umount") + self.device_calls("rm"))

    def test_full_unbind_linked_caps_directory_preserves_working_aliases(self):
        self.create_current_caps()
        result = self.run_helper("nvidia0")
        self.assertEqual(result.returncode, 0, result.stderr)
        mounted = self.mounted()
        owned = self.linked_caps_directory()
        identities = {path.name: path.stat().st_ino for path in owned.iterdir()}
        (self.root / "commands.jsonl").unlink()
        result = self.invoke("--unbind")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.mounted(), mounted)
        self.assertEqual({path.name: path.stat().st_ino for path in owned.iterdir()}, identities)
        self.assertFalse(self.calls("umount") + self.device_calls("rm"))

    def test_full_unbind_preflight_still_allows_owned_cleanup(self):
        paths = self.create_current_caps()
        result = self.run_helper("nvidia0", "nvidia-uvm")
        self.assertEqual(result.returncode, 0, result.stderr)
        (self.root / "commands.jsonl").unlink()
        result = self.invoke("--unbind")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.mounted(), {})
        self.assertTrue(all(not path.exists() for path in paths))
        self.assertEqual(self.ctl.lstat().st_ino, self.original[0])
        self.assertEqual(self.sentinel.read_bytes(), b"unselected content\n")

    def test_absent_caps_cleanup_does_not_require_a_device_table(self):
        directory = self.root / "dev/nvidia-caps"
        self.cap.unlink()
        directory.rmdir()
        devices = self.root / "proc/devices"
        for table in (None, "Character devices:\ninvalid nvidia-caps\n"):
            with self.subTest(table=table):
                if table is None:
                    devices.unlink(missing_ok=True)
                else:
                    devices.write_text(table)
                (self.root / "commands.jsonl").unlink(missing_ok=True)
                result = self.invoke("--unbind-caps")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertFalse(self.calls("awk") + self.calls("stat"))
                self.assertFalse(self.caps_mutations())
                self.assertFalse(directory.exists())

    def test_unbind_ignores_noncanonical_gpu_names(self):
        result = self.run_helper("nvidia0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.cap.unlink()
        (self.root / "dev/nvidia-caps").rmdir()
        dev = self.root / "dev"
        (dev / "nvidia12").touch()
        foreign = [dev / name for name in ("nvidia0-backup", "nvidia1old",
                   "nvidia01", "nvidia00", "nvidia12.bak")]
        for path in foreign:
            path.touch()
        original = {path: path.stat().st_ino for path in foreign}
        (self.root / "commands.jsonl").unlink()
        result = self.invoke("--unbind")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((dev / "nvidia0").exists())
        self.assertFalse((dev / "nvidia12").exists())
        self.assertEqual(self.mounted(), {})
        self.assertEqual({path: path.stat().st_ino for path in foreign}, original)
        for command in ("umount", "rm"):
            for row in self.device_calls(command):
                self.assertTrue(all(str(path) not in row[1:] for path in foreign))

    def test_full_unbind_absent_caps_still_removes_aliases_without_device_table(self):
        result = self.run_helper("nvidia0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.cap.unlink()
        (self.root / "dev/nvidia-caps").rmdir()
        (self.root / "proc/devices").unlink()
        (self.root / "commands.jsonl").unlink()
        result = self.invoke("--unbind")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.mounted(), {})
        self.assertFalse((self.root / "dev/nvidia0").exists())
        self.assertFalse(self.calls("awk"))
        self.assertTrue(self.calls("umount"))

    def test_absent_expected_or_dangling_caps_directory_is_not_acknowledged(self):
        identity = self.caps_directory_id()
        self.cap.unlink()
        directory = self.root / "dev/nvidia-caps"
        directory.rmdir()
        (self.root / "proc/devices").unlink()
        result = self.invoke("--unbind-caps", "--expect-directory", identity)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.calls("awk") + self.calls("stat"))
        directory.symlink_to(self.root / "missing-caps-directory")
        result = self.invoke("--unbind-caps")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(directory.is_symlink())
        self.assertFalse(self.caps_mutations())

    def test_reconcile_refuses_untrusted_caps_directory_before_node_mutations(self):
        directory = self.root / "dev/nvidia-caps"
        for owner, mode in ((1234, 0o755), (0, 0o775), (0, 0o757), (0, 0o1777)):
            with self.subTest(owner=owner, mode=oct(mode)):
                self.set_fake_metadata(directory, uid=owner, mode=mode)
                result = self.invoke("--reconcile-caps")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.unselected(), self.original)
                self.assertFalse(self.caps_mutations())
                self.assertFalse(self.device_calls("mktemp"))

    def test_full_bind_untrusted_caps_refusal_precedes_alias_mutations(self):
        directory = self.root / "dev/nvidia-caps"
        for owner, mode in ((1234, 0o755), (0, 0o777)):
            with self.subTest(owner=owner, mode=oct(mode)):
                self.set_fake_metadata(directory, uid=owner, mode=mode)
                result = self.invoke("--bind")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.mounted(), {})
                self.assertEqual(self.unselected(), self.original)
                self.assertFalse(self.calls("mount") + self.device_calls("rm") + self.calls("mknod"))

    def test_restore_refuses_untrusted_caps_directory_before_staging(self):
        directory = self.root / "dev/nvidia-caps"
        receipt = self.receipt(2, mode=0o400, uid=123, gid=456)
        for owner, mode in ((1234, 0o755), (0, 0o777)):
            with self.subTest(owner=owner, mode=oct(mode)):
                self.set_fake_metadata(directory, uid=owner, mode=mode)
                result = self.invoke("--restore-caps", receipt)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((directory / "nvidia-cap2").exists())
                self.assertFalse(self.caps_mutations())
                self.assertEqual(self.unselected(), self.original)

    def test_unbind_untrusted_caps_refusal_keeps_nodes_and_aliases(self):
        paths = self.create_current_caps()
        result = self.run_helper("nvidia0")
        self.assertEqual(result.returncode, 0, result.stderr)
        mounted = self.mounted()
        identities = [path.stat().st_ino for path in paths]
        directory = self.root / "dev/nvidia-caps"
        (self.root / "commands.jsonl").unlink()
        for owner, mode in ((1234, 0o755), (0, 0o777)):
            with self.subTest(owner=owner, mode=oct(mode)):
                self.set_fake_metadata(directory, uid=owner, mode=mode)
                for command in ("--unbind-caps", "--unbind"):
                    result = self.invoke(command)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")
                    self.assertEqual(self.mounted(), mounted)
                    self.assertEqual([path.stat().st_ino for path in paths], identities)
                    self.assertFalse(self.calls("umount") + self.device_calls("rm"))

    def test_correct_untrusted_real_caps_layout_remains_read_only_compatible(self):
        paths = self.create_current_caps()
        identities = [path.stat().st_ino for path in paths]
        self.set_fake_metadata(self.root / "dev/nvidia-caps", uid=1234, mode=0o777)
        result = self.invoke("--reconcile-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([path.stat().st_ino for path in paths], identities)
        self.assertFalse(self.caps_mutations())

    def test_correct_untrusted_linked_caps_layout_remains_read_only_compatible(self):
        self.create_current_caps()
        directory = self.linked_caps_directory()
        self.set_fake_metadata(directory, uid=1234, mode=0o777)
        identities = {path.name: path.stat().st_ino for path in directory.iterdir()}
        result = self.invoke("--bind")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({path.name: path.stat().st_ino for path in directory.iterdir()}, identities)
        self.assertTrue((self.root / "dev/nvidia-caps").is_symlink())
        self.assertFalse(self.caps_mutations())

    def test_create_rechecks_caps_trust_after_mktemp_before_privileged_operations(self):
        directory = self.root / "dev/nvidia-caps"
        receipt = self.receipt(2, mode=0o400)
        victim = self.root / "stage-victim"
        victim.mkdir()
        protected = victim / "node"
        protected.write_text("unrelated staging target")
        before = (protected.stat().st_ino, protected.stat().st_mode, protected.read_bytes())
        self.env["NODE_CAPS_UNSAFE_AFTER_MKTEMP"] = "stage-link"
        result = self.invoke("--restore-caps", receipt)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.device_calls("mktemp"))
        self.assertFalse(self.calls("mknod") + self.calls("chmod") + self.calls("chown") +
                         self.device_calls("ln") + self.device_calls("rm"))
        self.assertEqual((protected.stat().st_ino, protected.stat().st_mode, protected.read_bytes()), before)
        self.assertFalse((directory / "nvidia-cap2").exists())

    def test_metadata_repair_rechecks_caps_trust_after_mktemp(self):
        target = self.create_fake_char("nvidia-cap2", 240, 2, mode=0o444, uid=999, gid=888)
        before = (target.stat().st_ino, self.fake_metadata()[str(target)])
        self.env["NODE_CAPS_UNSAFE_AFTER_MKTEMP"] = "owner"
        result = self.invoke("--reconcile-caps", "--only-removed", self.receipt(2, mode=0o400, uid=123, gid=456))
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.device_calls("mktemp"))
        self.assertFalse(self.calls("mknod") + self.calls("chmod") + self.calls("chown") +
                         self.device_calls("ln") + self.device_calls("rm"))
        self.assertEqual((target.stat().st_ino, self.fake_metadata()[str(target)]), before)

    def recovery_state(self, namespace):
        directory = self.root / "run" / namespace
        directory.mkdir(mode=0o700, exist_ok=True)
        lock = directory / "lock"
        if not lock.exists():
            lock.touch(mode=0o600)
        return directory, lock

    def test_provisioning_refuses_saved_or_pending_journals_in_both_namespaces(self):
        for namespace in ("nvdriver-dev-reload-caps", "nvidia-rs-dev-reload"):
            directory, _ = self.recovery_state(namespace)
            journal = directory / "journal.json"
            for pending in (False, True):
                with self.subTest(namespace=namespace, pending=pending):
                    journal.write_text(json.dumps({"schema": 2, "cleanup_pending": pending,
                                                   "receipts": [self.receipt(2, mode=0o400)]}))
                    result = self.invoke("--bind")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("recovery journal", result.stderr)
                    self.assertEqual(self.unselected(), self.original)
                    self.assertFalse(self.calls("mount") + self.calls("umount") + self.device_calls("rm") + self.calls("mknod"))
                    journal.unlink()

    def test_default_reconcile_and_layout_refuse_malformed_linked_or_directory_journal(self):
        for namespace, command in (("nvdriver-dev-reload-caps", "--reconcile-caps"),
                                   ("nvidia-rs-dev-reload", "--check-layout")):
            directory, _ = self.recovery_state(namespace)
            journal = directory / "journal.json"
            for shape in ("malformed", "dangling-link", "directory"):
                with self.subTest(command=command, shape=shape):
                    if shape == "malformed":
                        journal.write_text("not valid JSON")
                    elif shape == "dangling-link":
                        journal.symlink_to(self.root / "absent-journal")
                    else:
                        journal.mkdir()
                    result = self.invoke(command)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("recovery journal", result.stderr)
                    self.assertEqual(self.unselected(), self.original)
                    self.assertFalse(self.caps_mutations())
                    journal.rmdir() if shape == "directory" else journal.unlink()

    def test_real_held_lock_without_journal_refuses_even_with_inherited_descriptor(self):
        for namespace in ("nvdriver-dev-reload-caps", "nvidia-rs-dev-reload"):
            _, path = self.recovery_state(namespace)
            with self.subTest(namespace=namespace), path.open("r+") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.env["NV_RS_DEV_RELOAD_CAPS_LOCK_FD"] = str(lock.fileno())
                self.env["NV_RS_DEV_RELOAD_LOCK_FD"] = str(lock.fileno())
                result = self.invoke("--bind", pass_fds=(lock.fileno(),))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("cannot acquire reload transaction lock", result.stderr)
                self.assertEqual(self.unselected(), self.original)
                self.assertFalse(self.calls("mount") + self.device_calls("rm") + self.calls("mknod"))
        self.env.pop("NV_RS_DEV_RELOAD_CAPS_LOCK_FD")
        self.env.pop("NV_RS_DEV_RELOAD_LOCK_FD")

    def test_selected_and_receipt_only_recovery_work_with_held_locks_and_journals(self):
        locks = []
        for namespace in ("nvdriver-dev-reload-caps", "nvidia-rs-dev-reload"):
            directory, path = self.recovery_state(namespace)
            (directory / "journal.json").write_text("pending recovery metadata")
            lock = path.open("r+")
            self.addCleanup(lock.close)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locks.append(lock)
        result = self.run_helper("nvidia0")
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = self.receipt(2, mode=0o400, uid=123, gid=456)
        result = self.invoke("--restore-caps", receipt)
        self.assertEqual(result.returncode, 0, result.stderr)
        target = self.root / "dev/nvidia-caps/nvidia-cap2"
        self.assertEqual(self.fake_metadata()[str(target)], {"mode": 0o400, "uid": 123, "gid": 456})
        self.forget_fake_char(target)
        result = self.invoke("--reconcile-caps", "--only-removed")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(target.exists())
        result = self.invoke("--reconcile-caps", "--only-removed", receipt)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.fake_metadata()[str(target)], {"mode": 0o400, "uid": 123, "gid": 456})
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap4323").exists())
        self.assertEqual(self.unselected(), self.original)
        self.assertFalse(self.calls("flock"))

    def test_default_provisioning_resumes_only_after_journal_clear_and_lock_release(self):
        self.cap.unlink()
        directory, path = self.recovery_state("nvdriver-dev-reload-caps")
        journal = directory / "journal.json"
        journal.write_text("recovery pending")
        result = self.invoke("--reconcile-caps")
        self.assertNotEqual(result.returncode, 0)
        with path.open("r+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            journal.unlink()
            result = self.invoke("--reconcile-caps")
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(self.calls("mknod"))
        result = self.invoke("--reconcile-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.fake_metadata()[str(self.root / "dev/nvidia-caps/nvidia-cap2")]["mode"], 0o444)

    def test_provisioning_refuses_unsafe_state_directories_and_locks(self):
        for fault in ("directory-owner", "directory-mode", "directory-link", "directory-file",
                      "lock-owner", "lock-mode", "lock-link", "lock-hardlink", "lock-directory"):
            with self.subTest(fault=fault):
                run = self.root / "run"
                shutil.rmtree(run)
                run.mkdir()
                metadata = {path: value for path, value in self.fake_metadata().items()
                            if not Path(path).is_relative_to(run)}
                (self.root / "metadata.json").write_text(json.dumps(metadata))
                directory, lock = self.recovery_state("nvdriver-dev-reload-caps")
                if fault == "directory-owner":
                    self.set_fake_metadata(directory, uid=1234)
                elif fault == "directory-mode":
                    directory.chmod(0o755)
                elif fault == "directory-link":
                    retained = run / "retained-directory"
                    directory.rename(retained)
                    directory.symlink_to(retained)
                elif fault == "directory-file":
                    shutil.rmtree(directory)
                    directory.write_text("foreign path")
                elif fault == "lock-owner":
                    self.set_fake_metadata(lock, uid=1234)
                elif fault == "lock-mode":
                    lock.chmod(0o644)
                elif fault == "lock-link":
                    target_directory = run / "valid-lock-target"
                    target_directory.mkdir(mode=0o700)
                    target = target_directory / "lock"
                    target.touch(mode=0o600)
                    lock.unlink()
                    lock.symlink_to(target)
                elif fault == "lock-hardlink":
                    os.link(lock, run / "other-lock-name")
                else:
                    lock.unlink()
                    lock.mkdir()
                result = self.invoke("--bind")
                self.assertNotEqual(result.returncode, 0)
                if fault == "lock-link":
                    self.assertIn("recovery lock must not be a symbolic link", result.stderr)
                self.assertEqual(self.unselected(), self.original)
                self.assertFalse(self.calls("mount") + self.device_calls("rm") + self.calls("mknod"))

    def test_provisioning_rechecks_directory_and_lock_identity_after_flock(self):
        for replacement in ("lock", "directory"):
            with self.subTest(replacement=replacement):
                shutil.rmtree(self.root / "run")
                (self.root / "run").mkdir()
                (self.root / "protocol-replaced-at-flock").unlink(missing_ok=True)
                self.env["NODE_REPLACE_PROTOCOL_AT_FLOCK"] = replacement
                result = self.invoke("--bind")
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue((self.root / "protocol-replaced-at-flock").exists())
                self.assertEqual(self.unselected(), self.original)
                self.assertFalse(self.calls("mount") + self.device_calls("rm") + self.calls("mknod"))

    def test_provisioning_holds_both_real_locks_through_alias_and_caps_mutations(self):
        self.env["NODE_REQUIRE_PROVISION_LOCKS"] = "1"
        result = self.invoke("--bind")
        self.assertEqual(result.returncode, 0, result.stderr)
        checked = [json.loads(line) for line in (self.root / "locked-mutations.jsonl").read_text().splitlines()]
        self.assertTrue(any(call[0] == "mount" for call in checked))
        self.assertTrue(any(call[0] == "mknod" for call in checked))
        for namespace in ("nvdriver-dev-reload-caps", "nvidia-rs-dev-reload"):
            with (self.root / "run" / namespace / "lock").open("r+") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_layout_preflight_creates_only_private_coordination_paths_under_permissive_umask(self):
        previous = os.umask(0)
        try:
            result = self.invoke("--check-layout")
        finally:
            os.umask(previous)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.unselected(), self.original)
        self.assertFalse(self.caps_mutations())
        for namespace in ("nvdriver-dev-reload-caps", "nvidia-rs-dev-reload"):
            directory = self.root / "run" / namespace
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((directory / "lock").stat().st_mode), 0o600)
            self.assertEqual([entry.name for entry in directory.iterdir()], ["lock"])

    def test_full_unbind_refuses_busy_locks_including_inherited_descriptors(self):
        paths = self.create_current_caps()
        self.assertEqual(self.run_helper("nvidia0").returncode, 0)
        mounted = self.mounted()
        identities = [path.stat().st_ino for path in paths]
        (self.root / "commands.jsonl").unlink()
        for namespace in ("nvdriver-dev-reload-caps", "nvidia-rs-dev-reload"):
            _, path = self.recovery_state(namespace)
            with self.subTest(namespace=namespace), path.open("r+") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.env["NV_RS_DEV_RELOAD_CAPS_LOCK_FD"] = str(lock.fileno())
                self.env["NV_RS_DEV_RELOAD_LOCK_FD"] = str(lock.fileno())
                result = self.invoke("--unbind", pass_fds=(lock.fileno(),))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("cannot acquire reload transaction lock", result.stderr)
                self.assertEqual(self.mounted(), mounted)
                self.assertEqual([path.stat().st_ino for path in paths], identities)
                self.assertFalse(self.calls("umount") + self.device_calls("rm"))

    def test_full_unbind_refuses_every_saved_journal_before_retiring_aliases(self):
        paths = self.create_current_caps()
        self.create_fake_char("nvidia-cap2", 240, 2, mode=0o400, uid=123, gid=456)
        self.assertEqual(self.run_helper("nvidia0").returncode, 0)
        mounted = self.mounted()
        before = [(path.stat().st_ino, self.fake_metadata()[str(path)]) for path in paths]
        (self.root / "commands.jsonl").unlink()
        for namespace in ("nvdriver-dev-reload-caps", "nvidia-rs-dev-reload"):
            directory, _ = self.recovery_state(namespace)
            journal = directory / "journal.json"
            for shape in ("saved", "pending", "malformed", "dangling-link"):
                with self.subTest(namespace=namespace, shape=shape):
                    # A negative-control assertion may stop before the normal
                    # cleanup below; each subcase still needs its own input.
                    journal.unlink(missing_ok=True)
                    if shape == "dangling-link":
                        journal.symlink_to(self.root / "absent-journal")
                    elif shape == "malformed":
                        journal.write_text("interrupted JSON")
                    else:
                        journal.write_text(json.dumps({"schema": 2, "cleanup_pending": shape == "pending",
                                                       "receipts": [self.receipt(2, mode=0o400, uid=123, gid=456)]}))
                    result = self.invoke("--unbind")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("recovery journal", result.stderr)
                    self.assertEqual(self.mounted(), mounted)
                    self.assertEqual([(path.stat().st_ino, self.fake_metadata()[str(path)]) for path in paths], before)
                    self.assertFalse(self.calls("umount") + self.device_calls("rm"))
                    journal.unlink()

    def test_full_unbind_holds_both_locks_through_alias_and_caps_retirement(self):
        paths = self.create_current_caps()
        self.assertEqual(self.run_helper("nvidia0").returncode, 0)
        self.env["NODE_REQUIRE_PROVISION_LOCKS"] = "1"
        result = self.invoke("--unbind")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.mounted())
        self.assertTrue(all(not path.exists() for path in paths))
        checked = [json.loads(line) for line in (self.root / "locked-mutations.jsonl").read_text().splitlines()]
        self.assertTrue(any(call[0] == "umount" for call in checked))
        self.assertTrue(any(call[0] == "rm" and Path(call[-1]).name == "nvidia-cap2" for call in checked))

    def test_full_unbind_refuses_a_changed_lock_namespace_before_alias_retirement(self):
        paths = self.create_current_caps()
        self.assertEqual(self.run_helper("nvidia0").returncode, 0)
        mounted = self.mounted()
        identities = [path.stat().st_ino for path in paths]
        (self.root / "commands.jsonl").unlink()
        for replacement in ("lock", "directory"):
            with self.subTest(replacement=replacement):
                shutil.rmtree(self.root / "run")
                (self.root / "run").mkdir()
                (self.root / "protocol-replaced-at-flock").unlink(missing_ok=True)
                self.env["NODE_REPLACE_PROTOCOL_AT_FLOCK"] = replacement
                result = self.invoke("--unbind")
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue((self.root / "protocol-replaced-at-flock").exists())
                self.assertEqual(self.mounted(), mounted)
                self.assertEqual([path.stat().st_ino for path in paths], identities)
                self.assertFalse(self.calls("umount") + self.device_calls("rm"))

    def test_selected_and_receipt_producing_unbind_remain_recovery_paths(self):
        paths = self.create_current_caps()
        self.assertEqual(self.run_helper("nvidia0").returncode, 0)
        for namespace in ("nvdriver-dev-reload-caps", "nvidia-rs-dev-reload"):
            directory, path = self.recovery_state(namespace)
            (directory / "journal.json").write_text("pending recovery")
            lock = path.open("r+")
            self.addCleanup(lock.close)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = self.run_helper("nvidia0", mode="--unbind")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.mounted())
        result = self.invoke("--unbind-caps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([row.split(":", 1)[0] for row in result.stdout.splitlines()], ["1", "2", "4323"])
        self.assertTrue(all(not path.exists() for path in paths))
        self.assertFalse(self.calls("flock"))

    def test_lock_creation_preserves_0600_under_a_real_default_acl(self):
        library = ctypes.util.find_library("acl")
        if library is None:
            self.skipTest("libacl is required to exercise a real default POSIX ACL")
        lib = ctypes.CDLL(library, use_errno=True)
        lib.acl_from_text.argtypes = [ctypes.c_char_p]
        lib.acl_from_text.restype = ctypes.c_void_p
        lib.acl_set_file.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
        lib.acl_set_file.restype = ctypes.c_int
        lib.acl_free.argtypes = [ctypes.c_void_p]
        lib.acl_free.restype = ctypes.c_int
        acl = lib.acl_from_text(b"u::rwx,g::r-x,o::r-x")
        if not acl:
            raise OSError(ctypes.get_errno(), "acl_from_text")
        try:
            for namespace in ("nvdriver-dev-reload-caps", "nvidia-rs-dev-reload"):
                directory, lock = self.recovery_state(namespace)
                lock.unlink()
                if lib.acl_set_file(os.fsencode(directory), 0x4000, acl) != 0:
                    error = ctypes.get_errno()
                    if error in (errno.EOPNOTSUPP, errno.ENOSYS):
                        self.skipTest("filesystem does not support default POSIX ACLs")
                    raise OSError(error, "acl_set_file default ACL")
                # Prove that this ACL actually defeats the old 0666+umask path.
                probe = directory / "old-creation-probe"
                old_umask = os.umask(0o077)
                try:
                    fd = os.open(probe, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o666)
                    os.close(fd)
                finally:
                    os.umask(old_umask)
                self.assertEqual(stat.S_IMODE(probe.stat().st_mode), 0o644)
                probe.unlink()
        finally:
            lib.acl_free(acl)
        result = self.invoke("--check-layout")
        self.assertEqual(result.returncode, 0, result.stderr)
        for namespace in ("nvdriver-dev-reload-caps", "nvidia-rs-dev-reload"):
            directory = self.root / "run" / namespace
            lock = directory / "lock"
            self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)
            self.assertEqual(lock.stat().st_nlink, 1)
            self.assertEqual([path.name for path in directory.iterdir()], ["lock"])
        self.assertFalse(self.calls("chmod"))
        self.assertEqual(self.unselected(), self.original)

    def test_lock_creation_preserves_0600_under_a_restrictive_caller_umask(self):
        # Bookkeeping remains accessible to the unprivileged fixture runner;
        # production lock files still use the actual inherited process umask.
        for name in ("mounts.json", "chars.json", "metadata.json", "mount-identities.json"):
            path = self.root / name
            path.write_text("{}")
            path.chmod(0o600)
        log = self.root / "commands.jsonl"
        log.write_text("")
        log.chmod(0o600)
        previous = os.umask(0o777)
        try:
            result = self.invoke("--check-recovery")
        finally:
            os.umask(previous)
        self.assertEqual(result.returncode, 0, result.stderr)
        for namespace in ("nvdriver-dev-reload-caps", "nvidia-rs-dev-reload"):
            directory = self.root / "run" / namespace
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((directory / "lock").stat().st_mode), 0o600)
        self.assertEqual(self.unselected(), self.original)

    def test_lock_publication_preserves_a_valid_concurrent_winner(self):
        self.env["NODE_LOCK_PUBLISH_RACE"] = "valid"
        result = self.invoke("--check-recovery")
        self.assertEqual(result.returncode, 0, result.stderr)
        winner = json.loads((self.root / "lock-publish-race").read_text())
        path = Path(winner["path"])
        self.assertEqual(path.stat().st_ino, winner["inode"])
        self.assertEqual(path.read_text(), "concurrent lock owner")
        self.assertEqual(path.stat().st_nlink, 1)
        self.assertFalse(list((self.root / "run").rglob(".lock.*")))
        self.assertEqual(self.unselected(), self.original)

    def test_lock_publication_refuses_an_unsafe_concurrent_winner_without_replacing_it(self):
        self.env["NODE_LOCK_PUBLISH_RACE"] = "mode"
        result = self.invoke("--check-recovery")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("mode 0600", result.stderr)
        winner = json.loads((self.root / "lock-publish-race").read_text())
        path = Path(winner["path"])
        self.assertEqual(path.stat().st_ino, winner["inode"])
        self.assertEqual(path.read_text(), "concurrent lock owner")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
        self.assertFalse(list((self.root / "run").rglob(".lock.*")))
        self.assertEqual(self.unselected(), self.original)

    def test_valid_lock_target_does_not_mask_a_missing_symlink_check(self):
        directory, lock = self.recovery_state("nvdriver-dev-reload-caps")
        target_directory = self.root / "run/valid-lock-target"
        target_directory.mkdir(mode=0o700)
        target = target_directory / "lock"
        target.write_text("independent valid lock target")
        target.chmod(0o600)
        before = (target.stat().st_dev, target.stat().st_ino, target.read_bytes())
        lock.unlink()
        lock.symlink_to(target)
        result = self.invoke("--check-layout")
        self.assertIn("recovery lock must not be a symbolic link", result.stderr)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((target.stat().st_dev, target.stat().st_ino, target.read_bytes()), before)
        self.assertEqual(target.stat().st_nlink, 1)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertFalse(self.calls("flock"))
        self.assertEqual(self.unselected(), self.original)

    def test_check_recovery_does_not_inspect_driver_or_device_layout(self):
        (self.root / "dev/nvidia-rs-rmapi-ctl").unlink()
        (self.root / "proc/devices").unlink()
        (self.root / "sys/module/nvidia").mkdir(parents=True)
        (self.root / "sys/bus/pci/drivers/nvidia").mkdir(parents=True)
        directory = self.linked_caps_directory()
        self.set_fake_metadata(directory, uid=1234, mode=0o777)
        before = (self.root / "dev/nvidia-caps").lstat().st_ino
        result = self.invoke("--check-recovery")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.calls("awk") + self.calls("cat") + self.calls("mountpoint"))
        self.assertTrue(self.calls("flock"))
        self.assertFalse(self.calls("mount") + self.calls("umount") + self.device_calls("rm") + self.calls("mknod"))
        self.assertEqual((self.root / "dev/nvidia-caps").lstat().st_ino, before)
        self.assertEqual(self.sentinel.read_bytes(), b"unselected content\n")

    def test_check_recovery_refuses_both_journals_and_live_locks_before_any_device_inspection(self):
        for namespace in ("nvdriver-dev-reload-caps", "nvidia-rs-dev-reload"):
            directory, path = self.recovery_state(namespace)
            journal = directory / "journal.json"
            journal.write_text("pending or malformed recovery")
            result = self.invoke("--check-recovery")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("recovery journal", result.stderr)
            journal.unlink()
            with path.open("r+") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = self.invoke("--check-recovery")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("cannot acquire reload transaction lock", result.stderr)
            self.assertEqual(self.unselected(), self.original)
            self.assertFalse(self.calls("awk") + self.calls("cat") + self.calls("mountpoint"))
            self.assertFalse(self.calls("mount") + self.calls("umount") + self.device_calls("rm") + self.calls("mknod"))

    def test_killed_lock_creator_leaves_a_single_link_lock_for_fresh_retry(self):
        self.env["NODE_LOCK_CREATE_KILL"] = "1"
        result = self.invoke("--check-recovery")
        self.assertNotEqual(result.returncode, 0)
        marker = self.root / "lock-creator-killed"
        self.assertTrue(marker.exists(), "the real creation subprocess must reach the injected kill boundary")
        created = json.loads(marker.read_text())
        lock = Path(created["path"])
        self.assertEqual(lock.stat().st_ino, created["inode"])
        self.assertFalse(self.caps_mutations())
        self.assertEqual(self.unselected(), self.original)
        self.env.pop("NODE_LOCK_CREATE_KILL")
        # Test the fresh invocation before inspecting the link count: the old
        # two-link publication must fail because recovery cannot adopt it.
        retried = self.invoke("--check-recovery")
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertEqual(lock.stat().st_ino, created["inode"])
        self.assertEqual(lock.stat().st_nlink, 1)
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)
        self.assertFalse(list((self.root / "run").rglob(".lock.*")))
        self.assertEqual(self.unselected(), self.original)

    def test_full_unbind_readonly_caps_failure_keeps_working_aliases(self):
        paths = self.create_current_caps()
        self.assertEqual(self.run_helper("nvidia0", "nvidia-uvm").returncode, 0)
        mounted = self.mounted()
        before = [(path.stat().st_ino, self.fake_metadata()[str(path)]) for path in paths]
        (self.root / "commands.jsonl").unlink()
        self.env["NODE_RM_FAIL"] = "nvidia-cap1"
        result = self.invoke("--unbind")
        self.assertEqual(self.mounted(), mounted)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertIn("nvidia-cap1 failed (exit 7)", result.stderr)
        self.assertEqual([(path.stat().st_ino, self.fake_metadata()[str(path)]) for path in paths], before)
        self.assertFalse(self.calls("umount") + self.calls("mount") + self.calls("mknod"))
        self.assertEqual(self.ctl.lstat().st_ino, self.original[0])

    def test_full_unbind_partial_caps_failure_restores_only_confirmed_permissions(self):
        paths = self.create_current_caps()
        first = self.create_fake_char("nvidia-cap1", 240, 1, mode=0o000, uid=123, gid=456)
        self.assertEqual(self.run_helper("nvidia0").returncode, 0)
        mounted = self.mounted()
        preserved = [(path.stat().st_ino, self.fake_metadata()[str(path)]) for path in paths[1:]]
        (self.root / "commands.jsonl").unlink()
        self.env["NODE_RM_FAIL"] = "nvidia-cap2"
        result = self.invoke("--unbind")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertIn("nvidia-cap2 failed (exit 7)", result.stderr)
        self.assertEqual(self.mounted(), mounted)
        self.assertEqual(self.fake_chars()[str(first)], "f0:1")
        self.assertEqual(self.fake_metadata()[str(first)], {"mode": 0o000, "uid": 123, "gid": 456})
        self.assertEqual([(path.stat().st_ino, self.fake_metadata()[str(path)]) for path in paths[1:]], preserved)
        self.assertEqual([call[-1] for call in self.calls("mknod")], ["1"])
        self.assertFalse(self.calls("umount") + self.calls("mount"))
        self.assertEqual(self.ctl.lstat().st_ino, self.original[0])

    def prepare_unbind_rollback(self):
        paths = self.create_current_caps()
        self.create_fake_char("nvidia-cap2", 240, 2, mode=0o400, uid=123, gid=456)
        self.create_fake_char("nvidia-cap4323", 240, 4323, mode=0o000, uid=789, gid=321)
        self.assertEqual(self.run_helper("nvidia0", "nvidia1").returncode, 0)
        mounted = self.mounted()
        metadata = {str(path): self.fake_metadata()[str(path)] for path in paths}
        (self.root / "commands.jsonl").unlink()
        self.env["NODE_UMOUNT_FAIL"] = "nvidia1"
        return paths, mounted, metadata

    def test_full_unbind_alias_failure_restores_original_mounts_and_caps(self):
        paths, mounted, metadata = self.prepare_unbind_rollback()
        self.env["NODE_REQUIRE_PROVISION_LOCKS"] = "1"
        result = self.invoke("--unbind")
        self.assertEqual(self.mounted(), mounted)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertIn("failed to retire alias", result.stderr)
        self.assertEqual({str(path): self.fake_metadata()[str(path)] for path in paths}, metadata)
        self.assertEqual([Path(call[-1]).name for call in self.calls("mount")], ["nvidia0"])
        self.assertFalse((self.root / "dev/nvidia-uvm").exists())
        self.assertFalse((self.root / "dev/nvidia-modeset").exists())
        self.assertEqual(self.ctl.lstat().st_ino, self.original[0])
        self.assertEqual(result.stdout, "")

    def test_full_unbind_failed_alias_restore_still_restores_known_caps(self):
        paths, _, metadata = self.prepare_unbind_rollback()
        self.env["NODE_FAIL_ONCE"] = "nvidia0"
        result = self.invoke("--unbind")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertIn("failed to restore original mounted alias", result.stderr)
        self.assertEqual(set(self.mounted()), {"nvidia1"})
        self.assertEqual({str(path): self.fake_metadata()[str(path)] for path in paths}, metadata)
        self.assertFalse((self.root / "dev/nvidia0").exists())
        self.assertFalse((self.root / "dev/nvidia-uvm").exists())

    def test_full_unbind_missing_mounted_source_refuses_before_any_device_change(self):
        paths = self.create_current_caps()
        self.assertEqual(self.run_helper("nvidia0").returncode, 0)
        mounted = self.mounted()
        identities = [path.stat().st_ino for path in paths]
        (self.root / "dev/nvidia-rs-rmapi-gpu0").unlink()
        (self.root / "commands.jsonl").unlink()
        result = self.invoke("--unbind")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no recoverable current driver source", result.stderr)
        self.assertEqual(self.mounted(), mounted)
        self.assertEqual([path.stat().st_ino for path in paths], identities)
        self.assertFalse(self.calls("umount") + self.device_calls("rm") + self.calls("mknod"))

    def test_full_unbind_changed_mounted_source_refuses_before_any_device_change(self):
        paths = self.create_current_caps()
        self.assertEqual(self.run_helper("nvidia0").returncode, 0)
        mounted = self.mounted()
        identities = [path.stat().st_ino for path in paths]
        # Preserve rdev while replacing the source inode underneath the old
        # bind mount; matching major/minor alone cannot authorize rollback.
        self.create_fake_char("nvidia-rs-rmapi-gpu0", 1, 3, directory=self.root / "dev")
        (self.root / "commands.jsonl").unlink()
        result = self.invoke("--unbind")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not match its current driver source", result.stderr)
        self.assertEqual(self.mounted(), mounted)
        self.assertEqual([path.stat().st_ino for path in paths], identities)
        self.assertFalse(self.calls("umount") + self.device_calls("rm") + self.calls("mknod"))

    def test_full_unbind_caps_rollback_preserves_a_foreign_conflict_and_receipt_evidence(self):
        paths, mounted, metadata = self.prepare_unbind_rollback()
        self.env["NODE_CAP_CONFLICT_AT_UMOUNT_FAIL"] = "1"
        receipt = self.receipt(2, mode=0o400, uid=123, gid=456)
        result = self.invoke("--unbind")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(self.mounted(), mounted)
        conflict = paths[1]
        self.assertEqual(conflict.stat().st_ino, int((self.root / "rollback-conflict-inode").read_text()))
        self.assertEqual(conflict.read_text(), "concurrent capability owner")
        self.assertEqual(self.fake_chars()[str(conflict)], "f1:2")
        self.assertEqual(self.fake_metadata()[str(conflict)], {"mode": 0o444, "uid": 777, "gid": 888})
        for path in (paths[0], paths[2]):
            self.assertEqual(self.fake_metadata()[str(path)], metadata[str(path)])
        self.assertIn("capability rollback is incomplete", result.stderr)
        self.assertIn(receipt, result.stderr)

    def test_full_unbind_alias_rollback_preserves_a_foreign_mount(self):
        paths, _, metadata = self.prepare_unbind_rollback()
        self.env["NODE_ALIAS_CONFLICT_AT_UMOUNT_FAIL"] = "1"
        result = self.invoke("--unbind")
        self.assertEqual(result.returncode, 7, result.stderr)
        conflict = self.root / "dev/nvidia0"
        self.assertIn("refusing to replace an unexpected mount", result.stderr)
        self.assertEqual(self.mounted()["nvidia0"], str(conflict))
        self.assertEqual(conflict.stat().st_ino, int((self.root / "alias-conflict-inode").read_text()))
        self.assertEqual(conflict.read_text(), "concurrent alias owner")
        self.assertEqual({str(path): self.fake_metadata()[str(path)] for path in paths}, metadata)
        self.assertFalse(self.calls("mount"))

    def assert_unmounted_foreign_alias_preserved(self, kind):
        paths, _, metadata = self.prepare_unbind_rollback()
        self.env["NODE_ALIAS_CONFLICT_AT_UMOUNT_FAIL"] = kind
        result = self.invoke("--unbind")
        self.assertEqual(result.returncode, 7, result.stderr)
        conflict = self.root / "dev/nvidia0"
        self.assertIn("refusing to cover an unexpected path", result.stderr)
        self.assertNotIn("nvidia0", self.mounted())
        self.assertEqual(conflict.stat().st_ino, int((self.root / "alias-conflict-inode").read_text()))
        self.assertEqual(conflict.read_text(), "" if kind == "empty-file" else "concurrent alias owner")
        if kind == "character":
            self.assertEqual(self.fake_chars()[str(conflict)], "f2:0")
            self.assertEqual(self.fake_metadata()[str(conflict)], {"mode": 0o600, "uid": 777, "gid": 888})
        self.assertEqual({str(path): self.fake_metadata()[str(path)] for path in paths}, metadata)
        self.assertFalse(self.calls("mount"))
        self.assertEqual(self.ctl.lstat().st_ino, self.original[0])

    def test_full_unbind_alias_rollback_preserves_an_unmounted_foreign_character_device(self):
        self.assert_unmounted_foreign_alias_preserved("character")

    def test_full_unbind_alias_rollback_preserves_an_unmounted_foreign_file(self):
        self.assert_unmounted_foreign_alias_preserved("file")

    def test_full_unbind_alias_rollback_preserves_an_unmounted_foreign_empty_file(self):
        self.assert_unmounted_foreign_alias_preserved("empty-file")

    def test_full_unbind_alias_rollback_reuses_the_original_stub_after_failed_removal(self):
        paths, mounted, metadata = self.prepare_unbind_rollback()
        self.env.pop("NODE_UMOUNT_FAIL")
        self.env["NODE_RM_FAIL"] = "nvidia0"
        stub = self.root / "dev/nvidia0"
        original_inode = stub.stat().st_ino
        result = self.invoke("--unbind")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertIn("failed to retire alias", result.stderr)
        self.assertNotIn("original mounted aliases could not all be restored", result.stderr)
        self.assertEqual(self.mounted(), mounted)
        self.assertEqual(stub.stat().st_ino, original_inode)
        self.assertEqual({str(path): self.fake_metadata()[str(path)] for path in paths}, metadata)
        self.assertEqual([Path(call[-1]).name for call in self.calls("mount")], ["nvidia0"])

    def test_full_unbind_uncertain_caps_removal_restores_only_confirmed_receipts(self):
        paths = self.create_current_caps()
        self.create_fake_char("nvidia-cap2", 240, 2, mode=0o400, uid=123, gid=456)
        self.assertEqual(self.run_helper("nvidia0").returncode, 0)
        mounted = self.mounted()
        preserved = paths[2].stat().st_ino
        (self.root / "commands.jsonl").unlink()
        self.env["NODE_RM_UNLINK_SIGNAL"] = "nvidia-cap2"
        result = self.invoke("--unbind")
        self.assertEqual(result.returncode, 137, result.stderr)
        self.assertIn("nvidia-cap2 failed (exit 137)", result.stderr)
        self.assertEqual(self.mounted(), mounted)
        self.assertTrue(paths[0].exists())
        self.assertFalse(paths[1].exists(), "an unconfirmed removal cannot authorize reconstructed permissions")
        self.assertEqual(paths[2].stat().st_ino, preserved)
        self.assertEqual([call[-1] for call in self.calls("mknod")], ["1"])
        self.assertFalse(self.calls("umount") + self.calls("mount"))


if __name__ == "__main__":
    unittest.main()
