#!/usr/bin/env python3
"""Exercise dev_reload.sh with fake sysfs, procfs, devices and privileged tools.

Usage: python3 tools/test_dev_reload_gate.py [tools/dev_reload.sh]

The production shell script runs unchanged apart from relocating /sys/, /proc/
and /dev/. The real state helper owns real flock descriptors and atomically
writes real journal files; its UID and filesystem/PATH roots are relocated in
memory. Health, device aliases and privileged commands are fixtures. No real
sudo, service, kernel-module command or device operation is run.
"""

from __future__ import annotations

import argparse
import copy
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest


BDF = "0000:01:00.0"
SOURCE = Path(__file__).resolve().parents[1] / "tools" / "dev_reload.sh"

# One executable serves the fake privileged commands. Every filesystem mutation
# below names a fixed fixture path or first verifies containment in the fixture.
FIXTURE = r'''
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import time

root = Path(os.environ["NV_RELOAD_FIXTURE_ROOT"]).resolve()
case = os.environ["NV_RELOAD_FIXTURE_CASE"]
bdf = "0000:01:00.0"
driver = root / "sys/bus/pci/drivers/nvidia_rs"
device = driver / bdf
aliases = re.compile(r"nvidia(?:ctl|-uvm|-modeset|[0-9]+)")

def record(event):
    with (root / "events.jsonl").open("a") as f:
        f.write(json.dumps(event) + "\n")

def refuse(message):
    record("fixture_refusal:" + message)
    print("fixture refused: " + message, file=sys.stderr)
    return 97

def inside(path):
    result = Path(path).resolve()
    if not result.is_relative_to(root):
        raise RuntimeError("path outside fixture: " + str(path))
    return result

def children(argv, **kwargs):
    keep = tuple(int(os.environ[name]) for name in
                 ("NV_RS_LIFECYCLE_LOCK_FD", "NV_RS_DEV_RELOAD_LOCK_FD")
                 if name in os.environ)
    return subprocess.run(argv, check=False, pass_fds=keep, **kwargs).returncode

def check_inherited_locks():
    # Every command reached from a locked reload must retain both real open
    # file descriptions. An independent open must still be unable to lock it.
    for name, directory in (("NV_RS_LIFECYCLE_LOCK_FD", "nvdriver-lifecycle"),
                            ("NV_RS_DEV_RELOAD_LOCK_FD", "nvidia-rs-dev-reload")):
        value = os.environ.get(name)
        if value is None:
            if name == "NV_RS_LIFECYCLE_LOCK_FD" and "NV_RS_DEV_RELOAD_LOCK_FD" in os.environ:
                raise RuntimeError("reload command lost the lifecycle lock")
            continue
        info = os.fstat(int(value))
        path = root / "run" / directory / "lock"
        expected = path.stat(follow_symlinks=False)
        if (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino):
            raise RuntimeError("command inherited the wrong lock")
        with path.open("rb") as probe:
            try:
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise RuntimeError("command inherited an unlocked descriptor")

def before_mutation():
    # The actual journal must already exist before any service/module change.
    path = root / "run/nvidia-rs-dev-reload/journal.json"
    if not path.is_file():
        raise RuntimeError("mutation before durable journal")
    if not (root / "first-origin.json").exists():
        (root / "first-origin.json").write_bytes(path.read_bytes())
    else:
        current = json.loads(path.read_text())
        original = json.loads((root / "first-origin.json").read_text())
        # Cleanup progress may change; the original display/alias/service
        # snapshot remains immutable throughout every invocation.
        current.pop("capabilities", None)
        original.pop("capabilities", None)
        if current != original:
            raise RuntimeError("original recovery plan overwritten")

def caps_owner(minor, path):
    metadata = root / "caps-owners.json"
    owners = json.loads(metadata.read_text()) if metadata.exists() else {}
    info = path.stat()
    return owners.get(str(minor), [info.st_uid, info.st_gid])

def save_caps_owner(minor, owner):
    metadata = root / "caps-owners.json"
    owners = json.loads(metadata.read_text()) if metadata.exists() else {}
    if owner is None:
        owners.pop(str(minor), None)
    else:
        owners[str(minor)] = owner
    metadata.write_text(json.dumps(owners))

def caps_arguments(args):
    with (root / "caps-arguments.jsonl").open("a") as stream:
        stream.write(json.dumps(args) + "\n")

def run(name, args):
    check_inherited_locks()
    if name == "sudo":
        while args[:1] in (["-n"], ["--"]):
            args = args[1:]
        if not args or args[0] not in {"timeout", "true", "cat", "bash", "journalctl", "systemctl", "sh", "python3"}:
            return refuse("sudo arguments " + repr(args))
        return run(args[0], args[1:])
    if name == "python3":
        if not args or inside(args[0]) != root / "tools/dev_reload_state.py":
            return refuse("python helper arguments " + repr(args))
        spec = importlib.util.spec_from_file_location("reload_state_fixture", args[0])
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        # Production code stays byte-for-byte unchanged. Only privilege identity
        # and filesystem/PATH roots are relocated in this isolated process.
        helper.OWNER_UID = os.geteuid()
        helper.LIFECYCLE_DIR = root / "run/nvdriver-lifecycle"
        helper.STATE_DIR = root / "run/nvidia-rs-dev-reload"
        helper.BOOT_ID = root / "proc/sys/kernel/random/boot_id"
        helper.DEV_DIR = root / "dev"
        helper.MODULE_DIR = root / "sys/module"
        helper.PCI_DEVICES = root / "sys/bus/pci/devices"
        helper.SYSTEM_PATH = str(root / "bin")
        helper.INSTALLED_HELPER = root / "usr/local/sbin/nvdriver-bind-dev-nodes"
        helper.MANAGED_UNIT = root / "etc/systemd/system/nvdriver-devnodes.service"
        helper.UNIT_SEARCH_DIRS = tuple(root / path for path in (
            "etc/systemd/system", "run/systemd/system", "usr/lib/systemd/system", "lib/systemd/system",
        ))
        if case == "caps_state_interrupted" and args[1:2] == ["unbind-caps"]:
            original_command = helper.command
            def interrupt_receipt_handoff(argv, **kwargs):
                result = original_command(argv, **kwargs)
                if argv[:3] == ["bash", "tools/bind_dev_nodes.sh", "--unbind-caps"]:
                    # Model the state process dying after cleanup, before it
                    # confirms receipt persistence. Its caller sees status137,
                    # unlike a settled helper failure normalized to status2.
                    raise SystemExit(137)
                return result
            helper.command = interrupt_receipt_handoff
        sys.argv = [args[0], *args[1:]]
        return helper.main()
    if name == "true":
        return 0
    if name == "timeout":
        if args[:1] == ["--foreground"]:
            args = args[1:]
        if len(args) < 4 or args[:2] != ["-k", "5"] or args[2] not in {"30", "60"}:
            return refuse("timeout arguments " + repr(args))
        if args[3] not in {"systemctl", "sh", "rmmod", "insmod"}:
            return refuse("timeout command " + repr(args[3:]))
        return run(args[3], args[4:])
    if name in {"ls", "readlink"}:
        if name == "ls" and args[:1] == ["-l"]:
            for path in args[1:]:
                inside(path)
            return children([str(root / "bin/real-ls"), *args])
        if name == "ls" and args != ["-1", str(root / "proc/123/fd")]:
            return refuse("unexpected fd listing")
        if name == "ls" and case == "holder_inspection_failure":
            return 1
        path = Path(args[-1])
        inside(path.parent)
        if name == "readlink" and case == "transient_fd" and path.name == "8":
            path.unlink()
        return children([str(root / "bin" / ("real-" + name)), *args])
    if name == "cat":
        inside(args[-1])
        return children([str(root / "bin/cat"), *args])
    if name == "fixture-step" and args == ["alias", "--list-bound"]:
        return run("bash", ["tools/bind_dev_nodes.sh", "--list-bound"])
    if name == "bash":
        if args == ["tools/bind_dev_nodes.sh", "--list-bound"]:
            if case == "foreign_alias":
                return 1
            for path in sorted((root / "dev").iterdir()):
                if aliases.fullmatch(path.name):
                    rc = run("mountpoint", ["--nofollow", "-q", "--", str(path)])
                    if rc == 0:
                        print(path.name)
                    elif rc != 32:
                        return rc
            return 0
        if len(args) == 2 and args[1] == "--nv-rs-lifecycle-locked" and \
           inside(args[0]) in (root / "install.sh", root / "uninstall.sh"):
            # Lifecycle tests use tiny fixture-only POSIX scripts at the two
            # fixed host entry paths; no real installer can reach this branch.
            return children([str(root / "bin/sh"), *args], cwd=root)
        if len(args) < 2 or args[0] != "tools/bind_dev_nodes.sh" or args[1] not in {"--bind", "--unbind", "--reconcile-caps", "--unbind-caps", "--restore-caps"}:
            return refuse("bash arguments " + repr(args))
        if args[1] in {"--restore-caps", "--reconcile-caps"}:
            receipt = r"(?:1|2|4323):[0-7]{4}(?::(?:0|[1-9][0-9]*)){4}"
            values = args[2:]
            if args[1] == "--reconcile-caps" and values[:1] == ["--only-removed"]:
                values = values[1:]
            if ((args[1] == "--restore-caps" and len(args) < 3) or
                any(not re.fullmatch(receipt, value) for value in values)):
                return refuse("capability receipt " + repr(args))
        elif args[1] == "--unbind-caps":
            if len(args) != 2 and (len(args) != 4 or args[2] != "--expect-directory" or
                not re.fullmatch(r"(?:0|[1-9][0-9]*):[1-9][0-9]*", args[3])):
                return refuse("capability directory selector " + repr(args))
        elif len(args) > 2 and (args[2] != "--only" or len(args) < 4 or
                                not all(aliases.fullmatch(value) for value in args[3:])):
            return refuse("alias selector " + repr(args))
        return children([str(root / "bin/sh"), *args], cwd=root)
    if name == "systemctl":
        if args[:3] == ["show", "--no-pager", "--all"]:
            properties = ("LoadState", "ActiveState", "SubState", "MainPID", "ControlPID", "Job",
                          "FragmentPath", "DropInPaths", "NeedDaemonReload", "Type", "RemainAfterExit")
            if args != ["show", "--no-pager", "--all", *("--property=" + name for name in properties), "--", "nvdriver-devnodes.service"]:
                return refuse("managed service inspection arguments " + repr(args))
            with (root / "managed-service-queries.jsonl").open("a") as stream:
                stream.write(json.dumps(args) + "\n")
            if case == "devnodes_query_failure":
                return 6
            values = dict(zip(properties, ("not-found", "inactive", "dead", "0", "0", "", "", "", "no", "", "no")))
            saved = root / "managed-service.json"
            if saved.exists():
                values.update(json.loads(saved.read_text()))
            for name in properties:
                print(f"{name}={values[name]}")
            return 0
        if args == ["show", "-p", "LoadState", "--value", "nvidia-persistenced"]:
            if case == "service_query_failure":
                return 6
            print("not-found" if case in ("missing_service", "missing_active") else
                  "masked" if case == "masked_active" else "loaded")
            return 0
        if args == ["show", "-p", "ActiveState", "--value", "nvidia-persistenced"]:
            if case == "missing_service":
                print("inactive")
                return 0
            if case == "service_activity_failure":
                return 6
            if case == "pending_admission_changed":
                (device / "prepare_reload_state").write_text("frozen\n")
            print("activating" if case == "service_transient" else (root / "service-state").read_text().strip())
            return 0
        if args == ["is-active", "--quiet", "nvidia-persistenced"]:
            return int((root / "service-state").read_text().strip() != "active")
        if args in (["stop", "nvidia-persistenced"], ["start", "nvidia-persistenced"]):
            before_mutation()
            record("service_" + args[0])
            if args[0] == "stop":
                if case == "service_stop_failure":
                    return 5
                (root / "service-state").write_text("inactive\n")
                if case == "rollback_health_failure":
                    (root / "health-became-unsafe").touch()
                if case.startswith("rollback_core_"):
                    core = root / "sys/module/nvidia_rs"
                    state = case.removeprefix("rollback_core_")
                    if state == "missing":
                        shutil.rmtree(core)
                    else:
                        (core / "initstate").write_text(("" if state == "empty" else state) + "\n")
                if case in {"late_modeset", "late_drm"}:
                    module = "nvidia_rs_" + case.removeprefix("late_")
                    (root / "sys/module" / module).mkdir()
                if case in {"block_service_stop", "block_service_stop_ignore_term"}:
                    if case == "block_service_stop_ignore_term":
                        signal.signal(signal.SIGTERM, signal.SIG_IGN)
                    (root / "blocked-pid").write_text(str(os.getpid()))
                    (root / "blocked-ready").touch()
                    while not (root / "release-block").exists():
                        time.sleep(0.02)
                    (root / "blocked-exited").touch()
            else:
                if case == "service_start_failure":
                    return 5
                if case != "service_start_inactive":
                    (root / "service-state").write_text("active\n")
            return 0
        return refuse("systemctl arguments " + repr(args))
    if name == "mountpoint":
        if len(args) != 4 or args[:3] != ["--nofollow", "-q", "--"]:
            return refuse("mountpoint arguments " + repr(args))
        path = Path(args[3])
        if path.parent != root / "dev" or not aliases.fullmatch(path.name):
            return refuse("mountpoint outside alias set")
        if case == "mountpoint_error":
            return 1
        if (root / "native-major-active").exists() and path.name == "nvidiactl":
            return 32
        return 0 if path.exists() and not path.is_symlink() else 32
    if name == "umount":
        if len(args) != 2 or args[0] != "--":
            return refuse("umount arguments " + repr(args))
        path = inside(args[1])
        if path.parent != root / "dev" or not aliases.fullmatch(path.name):
            return refuse("umount outside alias set")
        before_mutation()
        path.unlink()
        return 0
    if name == "udevadm" and args == ["settle"]:
        return 6 if case in {"udev_failure", "udev_and_alias_failure"} else 0
    if name == "modinfo":
        if args[:1] == ["-n"]:
            image = root / "installed" / (args[1] + ".ko.zst")
            print(image)
        elif args[:2] == ["-F", "name"]:
            print(inside(args[2]).name.split(".")[0])
        elif args[:2] == ["-F", "vermagic"]:
            print("fixture-kernel SMP")
        else:
            return refuse("modinfo " + repr(args))
        return 0
    if name == "uname" and args == ["-r"]:
        print("fixture-kernel")
        return 0
    if name == "journalctl":
        print("fixture kernel log")
        return 0
    if name == "fixture-step":
        if len(args) == 2 and args[0] == "host" and args[1] in {"install", "uninstall"}:
            if "NV_RS_LIFECYCLE_LOCK_FD" not in os.environ:
                return refuse("host mutation without lifecycle lock")
            if "NV_RS_DEV_RELOAD_LOCK_FD" in os.environ:
                return refuse("host supervisor must not hold a reload journal lock")
            record("host_" + args[1])
            (root / "host-ready").touch()
            if case == "block_host_ignore_term":
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                while not (root / "release-host").exists():
                    time.sleep(0.02)
            (root / "host-exited").touch()
            return 0
        if args == ["health", "pre"]:
            record("health_pre")
            return 1 if case == "health_failure" or (root / "health-became-unsafe").exists() else 0
        if args == ["health", "pre-unbind", bdf]:
            record("health_pre_unbind")
            return 1 if case == "health_pre_unbind_failure" else 0
        if args == ["health", "post"]:
            record("health_post")
            return 1 if case == "post_health_failure" else 0
        if args[:2] == ["alias", "--unbind-caps"]:
            before_mutation()
            record("caps_unbind")
            caps_arguments(args[1:])
            plan = json.loads((root / "run/nvidia-rs-dev-reload/journal.json").read_text())
            if plan["schema"] == 2 and not plan["capabilities"]["cleanup_pending"]:
                return refuse("capability cleanup started before its durable pending fence")
            if case == "caps_unbind_failure":
                return 8
            registration = root / "caps-registration"
            major = registration.read_text().strip() if registration.exists() else None
            caps = root / "dev/nvidia-caps"
            if case == "caps_replace_before_pin":
                # The state helper has already passed its original lstat.
                # The privileged helper must reject this new directory before
                # deleting even a correctly numbered, registered device.
                caps.rename(root / "caps-before-pin")
                caps.mkdir()
                (caps / "nvidia-cap2").write_text(f"{major}:2\n")
                (root / "replacement-cap-inode").write_text(str((caps / "nvidia-cap2").stat().st_ino))
            if args[2:3] == ["--expect-directory"]:
                if not caps.is_dir() or caps.is_symlink():
                    return 8
                info = caps.stat()
                if f"{info.st_dev}:{info.st_ino}" != args[3]:
                    return 8
            # Fake regular files stand in for character devices. Match the
            # helper's whole-set preflight: unproven canonical devices stop all
            # removal, including when no driver major is currently registered.
            for minor in (1, 2, 4323):
                path = root / "dev/nvidia-caps" / f"nvidia-cap{minor}"
                if path.is_symlink() or (path.exists() and
                    (not path.is_file() or major is None or path.read_text() != f"{major}:{minor}\n")):
                    return 8
            if registration.exists():
                for minor in (1, 2, 4323):
                    path = root / "dev/nvidia-caps" / f"nvidia-cap{minor}"
                    if path.is_file() and not path.is_symlink() and path.read_text() == f"{major}:{minor}\n":
                        node_info = path.stat()
                        dir_info = path.parent.stat()
                        uid, gid = caps_owner(minor, path)
                        receipt = f"{minor}:{stat.S_IMODE(node_info.st_mode):04o}:{uid}:{gid}:{dir_info.st_dev}:{dir_info.st_ino}"
                        path.unlink()
                        save_caps_owner(minor, None)
                        if case == "block_caps_cleanup_ignore_term":
                            signal.signal(signal.SIGTERM, signal.SIG_IGN)
                            (root / "blocked-pid").write_text(str(os.getpid()))
                            (root / "blocked-ready").touch()
                            while not (root / "release-block").exists():
                                time.sleep(0.02)
                            (root / "blocked-exited").touch()
                            # Its supervising state process may already be
                            # gone. Leave the unlink deliberately unreceipted.
                            return 0
                        if case == "caps_unbind_interrupted":
                            # Model an unconfirmed unlink before its receipt
                            # reached the state helper, without killing tests.
                            return 137
                        if case in {"caps_unbind_invalid_receipt", "caps_invalid_receipt_modeset_failure"}:
                            print("2:0400:$(touch pwned):0:1:1", flush=True)
                            return 0
                        print(receipt, flush=True)
                        if case == "caps_unbind_replaced_directory":
                            path.parent.rename(root / "old-caps")
                            (root / "dev/nvidia-caps").mkdir()
                            return 8
                        if case == "caps_unbind_partial_failure":
                            return 8
            return 0
        if args[:2] == ["alias", "--restore-caps"]:
            before_mutation()
            record("caps_restore")
            caps_arguments(args[1:])
            registration = root / "caps-registration"
            if not registration.exists():
                return 8
            major = registration.read_text().strip()
            result = 0
            for receipt in args[2:]:
                minor, mode, uid, gid, directory_device, directory_inode = receipt.split(":")
                caps = root / "dev/nvidia-caps"
                directory = caps.stat()
                if (str(directory.st_dev), str(directory.st_ino)) != (directory_device, directory_inode):
                    result = 8
                    continue
                path = caps / f"nvidia-cap{minor}"
                allowed_mode = int(mode, 8) & (0o444 if minor == "2" else 0o400)
                if path.exists() or path.is_symlink():
                    info = path.stat()
                    if (not path.is_file() or path.read_text() != f"{major}:{minor}\n" or
                        caps_owner(minor, path) != [int(uid), int(gid)] or
                        stat.S_IMODE(info.st_mode) & ~allowed_mode):
                        result = 8
                else:
                    path.write_text(f"{major}:{minor}\n")
                    path.chmod(allowed_mode)
                    save_caps_owner(minor, [int(uid), int(gid)])
            return result
        if args[:2] == ["alias", "--reconcile-caps"]:
            before_mutation()
            record("caps_reconcile")
            caps_arguments(args[1:])
            if case == "caps_reconcile_failure":
                return 8
            registration = root / "caps-registration"
            caps = root / "dev/nvidia-caps"
            saved = {}
            only_removed = args[2:3] == ["--only-removed"]
            for receipt in args[3:] if only_removed else args[2:]:
                minor, mode, uid, gid, directory_device, directory_inode = receipt.split(":")
                if not caps.is_dir() or caps.is_symlink():
                    return 8
                directory = caps.stat()
                if (str(directory.st_dev), str(directory.st_ino)) != (directory_device, directory_inode):
                    return 8
                saved[minor] = (int(mode, 8), [int(uid), int(gid)])
            if saved and not registration.exists():
                return 8
            if only_removed and not saved:
                return 0
            if registration.exists():
                major = registration.read_text().strip()
                caps.mkdir(exist_ok=True)
                for minor in map(int, saved) if only_removed else (1, 2, 4323):
                    policy = 0o444 if minor == 2 else 0o400
                    mode, owner = saved.get(str(minor), (policy, [os.geteuid(), os.getegid()]))
                    path = caps / f"nvidia-cap{minor}"
                    path.write_text(f"{major}:{minor}\n")
                    path.chmod(mode & policy)
                    save_caps_owner(minor, owner)
            return 0
        if args[:2] == ["alias", "--unbind"]:
            before_mutation()
            record("alias_unbind")
            if args[2:3] == ["--only"]:
                names = args[3:]
            else:
                names = [path.name for path in (root / "dev").iterdir() if aliases.fullmatch(path.name)]
                shutil.rmtree(root / "dev/nvidia-caps", ignore_errors=True)
            for name in names:
                path = root / "dev" / name
                if path.exists() and not path.is_symlink():
                    path.unlink()
            if case in {"alias_failure", "ada_alias_failure"}:
                return 7
            if case == "late_target_bind":
                device.symlink_to(root / "sys/bus/pci/devices" / bdf, target_is_directory=True)
            if case == "reopened_binding":
                (device / "prepare_reload_state").write_text("open\n")
            return 0
        if args[:2] == ["alias", "--bind"]:
            before_mutation()
            record("alias_bind")
            if args[2:3] == ["--only"]:
                names = args[3:]
            else:
                names = ["nvidiactl", "nvidia-uvm", "nvidia0"]
                if (root / "sys/module/nvidia_rs_modeset").is_dir():
                    names.append("nvidia-modeset")
            if case == "missing_uvm_source" and "nvidia-uvm" in names:
                return 7
            for name in names:
                path = root / "dev" / name
                if path.is_symlink():
                    path.unlink()
                path.write_text("fixture alias\n")
            return 7 if case in {"alias_bind_failure", "udev_and_alias_failure"} else 0
        return refuse("fixture step " + repr(args))
    if name == "sh":
        if args == ["-s"]:
            return children([str(root / "bin/sh"), *args])
        if len(args) == 4 and args[:3] == ["-c", 'printf "1\\n" > "$1"', "sh"]:
            if inside(args[3]) != inside(device / "prepare_reload"):
                return refuse("unexpected prepare path")
            before_mutation()
            record("prepare")
            if case in {"prepare_failure", "prepare_frozen_failure", "prepare_timeout"}:
                (device / "prepare_reload_state").write_text("frozen\n")
                return 124 if case == "prepare_timeout" else 5
            if case == "prepare_refused":
                return 5
            result = children([str(root / "bin/sh"), *args])
            if result == 0:
                (device / "prepare_reload_state").write_text("frozen\n")
                record("prepare_complete")
            return result
        if len(args) == 5 and args[:3] == ["-c", 'printf "%s\\n" "$1" > "$2"', "sh"]:
            if args[3] != bdf or inside(args[4]) != driver / "unbind":
                return refuse("unexpected unbind target")
            before_mutation()
            record("unbind")
            if case == "unbind_failure":
                return 8
            result = children([str(root / "bin/sh"), *args])
            if result == 0:
                device.unlink()
                if case == "second_gpu_bind":
                    (driver / "0000:02:00.0").symlink_to(root / "sys/bus/pci/devices" / bdf)
            return result
        return refuse("shell payload " + repr(args))
    if name == "rmmod":
        before_mutation()
        if args in (["nvidia_rs_drm"], ["nvidia_rs_modeset"]):
            module = args[0]
            record("rmmod_" + module)
            if case == "drm_timeout" and module == "nvidia_rs_drm":
                return 124
            if case in {"modeset_failure", "rollback_failure"} and module == "nvidia_rs_modeset":
                return 6
            shutil.rmtree(root / "sys/module" / module)
            if case == "display_reappeared" and module == "nvidia_rs_modeset":
                original = json.loads((root / "first-origin.json").read_text())
                for name in ("modeset", "drm"):
                    parameters = root / "sys/module" / ("nvidia_rs_" + name) / "parameters"
                    parameters.mkdir(parents=True)
                    for key, value in original["modules"][name]["parameters"].items():
                        (parameters / key).write_text(str(value) + "\n")
            return 0
        if args != ["nvidia_rs"] or device.exists():
            return refuse("rmmod before unbind or wrong module")
        record("rmmod")
        if case == "core_rmmod_failure":
            return 9
        registration = root / "caps-registration"
        if registration.exists():
            major = registration.read_text().strip()
            for minor in (1, 2, 4323):
                path = root / "dev/nvidia-caps" / f"nvidia-cap{minor}"
                if path.is_file() and path.read_text() == f"{major}:{minor}\n":
                    return refuse("owned capability node remained across unregister")
            registration.unlink()
        shutil.rmtree(root / "sys/module/nvidia_rs")
        return 0
    if name == "insmod":
        before_mutation()
        image = inside(args[0])
        if not image.is_file() or image.parent not in (root / "installed", root / "kernel-open"):
            return refuse("unexpected module image")
        module = image.name.split(".")[0]
        record("insmod_" + module)
        if module == "nvidia_rs" and case == "native_major_restore":
            (root / "native-major-active").touch()
        if case == "core_insmod_exit3" and module == "nvidia_rs":
            return 3
        if case == "rollback_failure" or (case == "core_insmod_failure" and module == "nvidia_rs"):
            return 9
        if case in {"modeset_insmod_failure", "caps_invalid_receipt_modeset_failure"} and module == "nvidia_rs_modeset":
            return 9
        path = root / "sys/module" / module
        path.mkdir()
        params = path / "parameters"
        params.mkdir()
        for argument in args[1:]:
            name, value = argument.split("=", 1)
            if not re.fullmatch(r"[a-z_]+", name):
                return refuse("unexpected module parameter")
            if name == "uvm_sysfs_compat" and (params / name).exists():
                return refuse("duplicate uvm_sysfs_compat parameter")
            (params / name).write_text(value + "\n")
        if module == "nvidia_rs":
            (root / "caps-registration").write_text("241\n")
            device.symlink_to(root / "sys/bus/pci/devices" / bdf)
            (device / "prepare_reload_state").write_text("open\n")
            (path / "initstate").write_text("live\n")
        return 0
    return refuse("unexpected command " + name)

try:
    sys.exit(run(Path(sys.argv[0]).name, sys.argv[1:]))
except Exception as error:
    sys.exit(refuse(str(error)))
'''


class ReloadGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="nv-reload-gate-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        # Literal path relocation must remain valid in the script's unquoted
        # variable assignments as well as its quoted filenames.
        self.assertRegex(str(self.root), r"^[A-Za-z0-9_./-]+$")
        for name in ("tools", "bin", "dev", "installed", "kernel-open", "run", "proc/123/fd", "proc/sys/kernel/random", "sys/module/nvidia_rs/parameters"):
            (self.root / name).mkdir(parents=True)
        self.driver = self.root / "sys/bus/pci/drivers/nvidia_rs"
        self.driver.mkdir(parents=True)
        self.device = self.root / "sys/bus/pci/devices" / BDF
        self.device.mkdir(parents=True)
        (self.driver / BDF).symlink_to(self.device, target_is_directory=True)
        (self.device / "device").write_text("0x28a0\n")
        (self.device / "prepare_reload").write_text("")
        (self.device / "prepare_reload_state").write_text("open\n")
        (self.driver / "unbind").write_text("")
        (self.root / "sys/module/nvidia_rs/initstate").write_text("live\n")
        (self.root / "proc/123/comm").write_text("cuda-holder\n")
        (self.root / "dev/nvidiactl").write_text("fixture alias\n")
        (self.root / "service-state").write_text("active\n")
        (self.root / "caps-registration").write_text("240\n")
        (self.root / "proc/sys/kernel/random/boot_id").write_text("00000000-1111-2222-3333-444444444444\n")
        self.journal = self.root / "run/nvidia-rs-dev-reload/journal.json"
        for name in ("nvidia_rs", "nvidia_rs_modeset", "nvidia_rs_drm"):
            (self.root / "kernel-open" / (name + ".ko")).touch()

        source = SOURCE.read_text()
        # Fail closed if a future version bypasses PATH with a system executable.
        executable_lines = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
        self.assertIsNone(re.search(r"/(?:usr/)?s?bin/", executable_lines), "absolute executable needs a fixture")
        for name in ("sys", "proc", "dev"):
            source = source.replace(f"/{name}/", f"{self.root}/{name}/")
        (self.root / "tools/dev_reload.sh").write_text(source)
        state_source = Path(os.environ.get("NV_RELOAD_STATE_HELPER", SOURCE.with_name("dev_reload_state.py")))
        shutil.copyfile(state_source, self.root / "tools/dev_reload_state.py")
        (self.root / "tools/dev_health.sh").write_text('#!/bin/sh\nexec fixture-step health "$@"\n')
        (self.root / "tools/bind_dev_nodes.sh").write_text('#!/bin/sh\nexec fixture-step alias "$@"\n')

        fixture = self.root / "fixture.py"
        fixture.write_text(f"#!{sys.executable}\n" + FIXTURE)
        fixture.chmod(0o700)
        for name in ("sudo", "timeout", "systemctl", "mountpoint", "journalctl", "rmmod", "insmod",
                     "modinfo", "uname", "ls", "readlink", "fixture-step", "python3", "bash", "umount", "udevadm"):
            (self.root / "bin" / name).symlink_to(fixture)
        # Only explicit, nonprivileged shell/read utilities reach the host.
        for name in ("sh", "dirname", "date", "grep", "cat", "ls", "readlink", "tail"):
            command = shutil.which(name)
            if command is None:
                self.fail(f"required utility unavailable: {name}")
            fixture_name = "real-" + name if name in {"ls", "readlink"} else name
            (self.root / "bin" / fixture_name).symlink_to(command)

    def environment(self, case: str) -> dict[str, str]:
        return {
            "PATH": str(self.root / "bin"), "LC_ALL": "C", "PYTHONNOUSERSITE": "1",
            "NV_RS_DEV_RELOAD_BDF": BDF, "NV_RELOAD_FIXTURE_ROOT": str(self.root),
            "NV_RELOAD_FIXTURE_CASE": case,
        }

    def events(self) -> list[str]:
        log = self.root / "events.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def assert_original_plan(self, saved: bytes) -> None:
        original = json.loads((self.root / "first-origin.json").read_text())
        actual = json.loads(saved)
        original.pop("capabilities", None)
        actual.pop("capabilities", None)
        self.assertEqual(actual, original)

    def create_restricted_cap(self, minor: int = 2) -> Path:
        caps = self.root / "dev/nvidia-caps"
        caps.mkdir(exist_ok=True)
        node = caps / f"nvidia-cap{minor}"
        node.write_text(f"240:{minor}\n")
        node.chmod(0o400)
        (self.root / "caps-owners.json").write_text(json.dumps({str(minor): [9123, 9124]}))
        return node

    def assert_restricted_cap(self, major: int = 241, minor: int = 2) -> None:
        node = self.root / "dev/nvidia-caps" / f"nvidia-cap{minor}"
        self.assertEqual(node.read_text(), f"{major}:{minor}\n")
        self.assertEqual(stat.S_IMODE(node.stat().st_mode), 0o400)
        self.assertEqual(json.loads((self.root / "caps-owners.json").read_text())[str(minor)], [9123, 9124])

    def caps_arguments(self) -> list[list[str]]:
        log = self.root / "caps-arguments.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def run_case(self, case: str, *options: str, unload_only: bool = True) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        # The entire production supervisor, flock and journal execute for each
        # invocation. Only privileged commands and OS namespace roots are fake.
        if not self.journal.exists():
            (self.root / "first-origin.json").unlink(missing_ok=True)
        result = subprocess.run(
            [str(self.root / "bin/sh"), "tools/dev_reload.sh", *options,
             *(["--unload-only"] if unload_only else [])],
            cwd=self.root, env=self.environment(case), text=True, capture_output=True,
            timeout=20, check=False,
        )
        events = self.events()
        (self.root / "events.jsonl").unlink(missing_ok=True)
        self.assertFalse(
            [event for event in events if event.startswith("fixture_refusal:")],
            f"unexpected fixture operation: {events}\n{result.stdout}{result.stderr}",
        )
        return result, events

    def assert_bound(self, events: list[str]) -> None:
        self.assertTrue((self.driver / BDF).is_symlink())
        self.assertTrue((self.root / "sys/module/nvidia_rs").is_dir())
        self.assertEqual((self.root / "dev/nvidiactl").read_text(), "fixture alias\n")
        self.assertEqual((self.driver / "unbind").read_text(), "")
        self.assertTrue({"alias_unbind", "unbind", "rmmod"}.isdisjoint(events), events)

    def load_display_modules(self) -> None:
        for module in ("nvidia_rs_drm", "nvidia_rs_modeset"):
            (self.root / "sys/module" / module).mkdir()
            (self.root / "installed" / (module + ".ko.zst")).touch()

    def use_non_ada_device(self) -> None:
        (self.device / "device").write_text("0x1db4\n")
        (self.device / "prepare_reload").unlink()
        (self.device / "prepare_reload_state").unlink()

    def test_invalid_or_missing_bdf_refuses_before_sudo_and_state(self) -> None:
        sudo = self.root / "bin/sudo"
        sudo.unlink()
        sudo.write_text('#!/bin/sh\nprintf "called\\n" > sudo-called\nexit 97\n')
        sudo.chmod(0o700)
        for bdf in ("", "0000:01:00.0/../../x", "ZZZZ:01:00.0", "0000:ff:1f.7"):
            for options in ([], ["--check"], ["--unload-only"]):
                with self.subTest(bdf=bdf, options=options):
                    env = self.environment("success")
                    env["NV_RS_DEV_RELOAD_BDF"] = bdf
                    result = subprocess.run(
                        [str(self.root / "bin/sh"), "tools/dev_reload.sh", *options],
                        cwd=self.root, env=env, text=True, capture_output=True, timeout=5,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertFalse((self.root / "sudo-called").exists())
                    self.assertFalse(self.journal.parent.exists())
                    self.assertEqual(self.events(), [])

    def test_unified_ada_prepares_before_unbind_and_unload(self) -> None:
        self.assertFalse((self.root / "sys/module/nvidia_rs/parameters/experimental_r620_ada").exists())
        result, events = self.run_case("success")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "caps_unbind", "prepare", "prepare_complete", "alias_unbind", "unbind", "rmmod"])
        self.assertEqual((self.device / "prepare_reload").read_text(), "1\n")
        self.assertEqual((self.driver / "unbind").read_text(), BDF + "\n")
        self.assertFalse((self.driver / BDF).exists())
        self.assertFalse((self.root / "sys/module/nvidia_rs").exists())

    def test_missing_persistence_unit_allows_reload(self) -> None:
        result, events = self.run_case("missing_service")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "caps_unbind", "prepare", "prepare_complete", "alias_unbind", "unbind", "rmmod"])

    def test_original_failed_persistence_is_inactive_and_never_restarted(self) -> None:
        for case, expected_status in (("success", 0), ("holder_inspection_failure", 1)):
            with self.subTest(case=case):
                (self.root / "service-state").write_text("failed\n")
                result, events = self.run_case(case, unload_only=False)
                self.assertEqual(result.returncode, expected_status, result.stdout + result.stderr)
                self.assertIn("service_stop", events)
                self.assertNotIn("service_start", events)
                self.assertFalse(json.loads((self.root / "first-origin.json").read_text())["persistence_active"])
                self.assertEqual((self.root / "service-state").read_text(), "inactive\n")
                self.assertFalse(self.journal.exists())

    def test_installed_service_stop_failure_preserves_driver(self) -> None:
        result, events = self.run_case("service_stop_failure")
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop"])
        self.assert_bound(events)

    def test_missing_attribute_refuses_ada_unbind(self) -> None:
        (self.device / "prepare_reload").unlink()
        result, events = self.run_case("missing_attribute")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no firmware shutdown gate", result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre"])
        self.assert_bound(events)

    def test_prepare_failure_keeps_binding_and_aliases(self) -> None:
        result, events = self.run_case("prepare_failure")
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "caps_unbind", "prepare"])
        self.assert_bound(events)

    def test_prepare_timeout_keeps_binding_and_aliases(self) -> None:
        result, events = self.run_case("prepare_timeout")
        self.assertEqual(result.returncode, 124, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "caps_unbind", "prepare"])
        self.assert_bound(events)

    def test_prepare_refusal_with_open_admission_restores_the_service(self) -> None:
        self.load_display_modules()
        result, events = self.run_case("prepare_refused")
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertEqual(events[-5:], ["prepare", "insmod_nvidia_rs_modeset", "insmod_nvidia_rs_drm", "health_pre", "service_start"])
        self.assert_bound(events)

    def test_missing_rollback_image_refuses_before_teardown(self) -> None:
        self.load_display_modules()
        (self.root / "installed/nvidia_rs_drm.ko.zst").unlink()
        result, events = self.run_case("missing_image")
        self.assertEqual(result.returncode, 2)
        self.assertIn("no usable rollback image for nvidia_rs_drm", result.stderr)
        self.assertEqual(events, [])
        self.assert_bound(events)

    def test_modeset_failure_uses_installed_drm_for_unload_rollback(self) -> None:
        self.load_display_modules()
        result, events = self.run_case("modeset_failure")
        self.assertEqual(result.returncode, 6, result.stdout + result.stderr)
        self.assertEqual(events[-5:], ["rmmod_nvidia_rs_drm", "rmmod_nvidia_rs_modeset",
                                      "insmod_nvidia_rs_drm", "health_pre", "service_start"])
        self.assert_bound(events)

    def test_persistence_restore_is_attempted_when_drm_restore_fails(self) -> None:
        self.load_display_modules()
        result, events = self.run_case("rollback_failure")
        self.assertEqual(result.returncode, 6, result.stdout + result.stderr)
        self.assertIn("failed (exit 9)", result.stderr)
        self.assertEqual(events[-3:], ["insmod_nvidia_rs_drm", "health_pre", "service_start"])
        self.assert_bound(events)

    def test_non_ada_alias_failure_rolls_back_partial_unmount(self) -> None:
        self.use_non_ada_device()
        self.load_display_modules()
        result, events = self.run_case("alias_failure")
        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertEqual(events[-6:], ["alias_unbind", "insmod_nvidia_rs_modeset",
                                      "insmod_nvidia_rs_drm", "alias_bind", "health_pre", "service_start"])
        self.assertTrue((self.root / "dev/nvidiactl").exists())
        self.assertTrue({"unbind", "rmmod"}.isdisjoint(events))

    def test_frozen_ada_retry_repeats_prepare_after_teardown_failure(self) -> None:
        for case, error in (("ada_alias_failure", 7), ("unbind_failure", 8)):
            with self.subTest(case=case):
                # Keep both attempts in the same fixture to exercise on-disk admission.
                (self.root / "first-origin.json").unlink(missing_ok=True)
                (self.device / "prepare_reload_state").write_text("open\n")
                (self.root / "dev/nvidiactl").touch()
                if not (self.driver / BDF).is_symlink():
                    (self.driver / BDF).symlink_to(self.device)
                    (self.root / "sys/module/nvidia_rs").mkdir()
                result, events = self.run_case(case)
                self.assertEqual(result.returncode, error, result.stdout + result.stderr)
                self.assertIn("prepare_complete", events)
                self.assertNotIn("service_start", events)
                result, events = self.run_case("success")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("health_pre_unbind", events)
                self.assertLess(events.index("prepare_complete"), events.index("unbind"))

    def test_frozen_admission_alone_never_authorizes_unbind(self) -> None:
        (self.device / "prepare_reload_state").write_text("frozen\n")
        result, events = self.run_case("prepare_frozen_failure")
        self.assertEqual(result.returncode, 5)
        self.assertEqual(events, ["health_pre", "service_stop", "caps_unbind", "prepare"])
        self.assert_bound(events)

    def test_refuses_selected_gpu_that_bound_after_discovery(self) -> None:
        (self.driver / BDF).unlink()
        result, events = self.run_case("late_target_bind")
        self.assertEqual(result.returncode, 1)
        self.assertIn("bound during reload", result.stderr)
        self.assertTrue({"prepare", "unbind", "rmmod"}.isdisjoint(events))

    def test_refuses_ada_if_the_binding_reopened_admission(self) -> None:
        result, events = self.run_case("reopened_binding")
        self.assertEqual(result.returncode, 1)
        self.assertIn("shutdown gate no longer covers", result.stderr)
        self.assertTrue({"unbind", "rmmod", "service_start"}.isdisjoint(events))

    def test_refuses_core_unload_if_a_second_gpu_bound_during_unbind(self) -> None:
        result, events = self.run_case("second_gpu_bind")
        self.assertEqual(result.returncode, 2)
        self.assertIn("0000:02:00.0", result.stderr)
        self.assertIn("unbind", events)
        self.assertNotIn("rmmod", events)

    def test_closing_an_unrelated_fd_does_not_abort_the_scan(self) -> None:
        (self.root / "proc/123/fd/8").symlink_to(self.root / "dev/null")
        result, events = self.run_case("transient_fd")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("rmmod", events)

    def test_holder_refuses_prepare_and_restores_service(self) -> None:
        (self.root / "dev/nvidia-rs0").write_text("")
        (self.root / "proc/123/fd/7").symlink_to(self.root / "dev/nvidia-rs0")
        result, events = self.run_case("holder")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cuda-holder", result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "health_pre", "service_start"])
        self.assert_bound(events)
        self.assertEqual((self.root / "service-state").read_text(), "active\n")
        self.assertFalse(self.journal.exists())

    def test_holder_refusal_keeps_new_plan_when_service_restoration_is_unconfirmed(self) -> None:
        (self.root / "proc/123/fd/7").symlink_to(self.root / "dev/nvidiactl")
        for case in ("service_start_failure", "service_start_inactive"):
            with self.subTest(case=case):
                result, events = self.run_case(case, unload_only=False)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "health_pre", "service_start"])
                self.assert_bound(events)
                self.assertEqual((self.root / "service-state").read_text(), "inactive\n")
                self.assertTrue(json.loads(self.journal.read_text())["persistence_active"])
                self.journal.unlink()
                (self.root / "service-state").write_text("active\n")

    def test_early_rollback_rechecks_health_before_restart(self) -> None:
        (self.root / "proc/123/fd/7").symlink_to(self.root / "dev/nvidiactl")
        result, events = self.run_case("rollback_health_failure", unload_only=False)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "health_pre"])
        self.assertIn("failed to restart nvidia-persistenced", result.stderr)
        self.assert_bound(events)
        self.assertEqual((self.root / "service-state").read_text(), "inactive\n")
        self.assertEqual(self.journal.read_bytes(), (self.root / "first-origin.json").read_bytes())

    def test_early_rollback_requires_a_live_core_before_restart(self) -> None:
        (self.root / "proc/123/fd/7").symlink_to(self.root / "dev/nvidiactl")
        for state in ("coming", "going", "empty", "missing"):
            with self.subTest(state=state):
                self.journal.unlink(missing_ok=True)
                (self.root / "service-state").write_text("active\n")
                (self.root / "sys/module/nvidia_rs/initstate").write_text("live\n")
                result, events = self.run_case("rollback_core_" + state, unload_only=False)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "health_pre"])
                self.assertIn("nvidia_rs is not live", result.stderr)
                self.assertTrue((self.driver / BDF).is_symlink())
                self.assertEqual((self.driver / "unbind").read_text(), "")
                self.assertEqual((self.root / "dev/nvidiactl").read_text(), "fixture alias\n")
                self.assertEqual((self.root / "service-state").read_text(), "inactive\n")
                self.assertEqual(self.journal.read_bytes(), (self.root / "first-origin.json").read_bytes())

    def test_holder_refusal_keeps_an_existing_plan_after_service_restoration(self) -> None:
        result, _ = self.run_case("post_health_failure", unload_only=False)
        self.assertNotEqual(result.returncode, 0)
        saved = self.journal.read_bytes()
        (self.root / "proc/123/fd/7").symlink_to(self.root / "dev/nvidiactl")
        result, events = self.run_case("holder", unload_only=False)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "health_pre", "service_start"])
        self.assertEqual((self.root / "service-state").read_text(), "active\n")
        self.assertEqual(self.journal.read_bytes(), saved)

    def test_retry_rejects_unsaved_live_display_dependencies_before_device_changes(self) -> None:
        result, _ = self.run_case("prepare_failure", unload_only=False)
        self.assertNotEqual(result.returncode, 0)
        saved = self.journal.read_bytes()
        node = self.create_restricted_cap()
        original = node.stat().st_ino, node.read_bytes()
        for module in ("nvidia_rs_modeset", "nvidia_rs_drm"):
            with self.subTest(module=module):
                live = self.root / "sys/module" / module
                live.mkdir()
                try:
                    result, events = self.run_case("success", unload_only=False)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("outside the saved recovery plan", result.stderr)
                    self.assertEqual(events, [])
                    self.assertEqual((node.stat().st_ino, node.read_bytes()), original)
                    self.assertEqual(self.journal.read_bytes(), saved)
                    self.assertTrue((self.driver / BDF).exists())
                finally:
                    live.rmdir()

    def test_late_unsaved_display_dependency_refuses_before_capability_cleanup(self) -> None:
        node = self.create_restricted_cap()
        original = node.stat().st_ino, node.read_bytes()
        for name in ("modeset", "drm"):
            with self.subTest(module=name):
                result, events = self.run_case("late_" + name, unload_only=False)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "health_pre", "service_start"])
                self.assertIn("outside the saved recovery plan", result.stderr)
                self.assertIn("keeping the plan", result.stderr)
                self.assert_bound(events)
                self.assertEqual((node.stat().st_ino, node.read_bytes()), original)
                plan = json.loads(self.journal.read_text())
                self.assertFalse(plan["modules"][name]["loaded"])
                self.assertEqual(plan["capabilities"], {"receipts": [], "cleanup_pending": False})
                self.assertEqual((self.root / "service-state").read_text(), "active\n")
                (self.root / "sys/module" / ("nvidia_rs_" + name)).rmdir()
                self.journal.unlink()

    def test_display_dependency_reappearing_after_rmmod_blocks_firmware_shutdown(self) -> None:
        expected = self.load_original_display()
        self.create_restricted_cap()
        result, events = self.run_case("display_reappeared", unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("live display dependency remains", result.stderr)
        self.assertTrue({"prepare", "alias_unbind", "unbind", "rmmod"}.isdisjoint(events))
        self.assertIn("caps_restore", events)
        self.assertIn("service_start", events)
        self.assert_restricted_cap(major=240)
        self.assert_original_restored(expected)

    def test_display_modules_stop_before_firmware_shutdown(self) -> None:
        self.load_display_modules()
        result, events = self.run_case("display")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            events,
            ["health_pre", "health_pre_unbind", "service_stop", "caps_unbind", "rmmod_nvidia_rs_drm", "rmmod_nvidia_rs_modeset",
             "prepare", "prepare_complete", "alias_unbind", "unbind", "rmmod"],
        )

    def test_display_unload_timeout_leaves_firmware_and_binding_in_place(self) -> None:
        self.load_display_modules()
        result, events = self.run_case("drm_timeout")
        self.assertEqual(result.returncode, 124, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "caps_unbind", "rmmod_nvidia_rs_drm"])
        self.assert_bound(events)
        self.assertEqual((self.device / "prepare_reload").read_text(), "")

    def test_check_passes_without_stopping_the_service(self) -> None:
        result, events = self.run_case("check", "--check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Reload preflight passed", result.stdout)
        self.assertEqual(events, ["health_pre", "health_pre_unbind"])
        self.assertFalse(self.journal.exists())
        self.assert_bound(events)
        self.assertEqual((self.device / "prepare_reload").read_text(), "")

    def test_modeset_alias_without_planned_provider_refuses_before_teardown(self) -> None:
        (self.root / "dev/nvidia-modeset").write_text("fixture stale alias\n")
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("saved modeset alias has no planned provider", result.stderr)
        self.assertTrue(set(events) <= {"health_pre", "health_pre_unbind"}, events)
        self.assertEqual((self.root / "service-state").read_text(), "active\n")
        self.assertFalse(self.journal.exists())
        self.assert_bound(events)

    def test_check_rejects_health_service_and_alias_inspection_failures(self) -> None:
        for case in ("health_pre_unbind_failure", "service_query_failure",
                     "service_activity_failure", "service_transient", "masked_active", "missing_active",
                     "mountpoint_error", "foreign_alias"):
            with self.subTest(case=case):
                result, events = self.run_case(case, "--check")
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("Reload preflight passed", result.stdout)
                self.assertFalse(self.journal.exists())
                self.assertTrue(set(events) <= {"health_pre", "health_pre_unbind"})
                self.assert_bound(events)

    def test_recovery_check_validates_current_state_without_replacing_plan(self) -> None:
        saved, _ = self.pending_reload()
        for case in ("service_query_failure", "service_activity_failure", "service_transient",
                     "masked_active", "missing_service", "mountpoint_error"):
            with self.subTest(case=case):
                result, events = self.run_case(case, "--check", unload_only=False)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("Reload preflight passed", result.stdout)
                self.assertEqual(self.journal.read_bytes(), saved)
                self.assertTrue(set(events) <= {"health_pre"})
        (self.root / "dev/nvidia1").touch()
        result, events = self.run_case("check", "--check", unload_only=False)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("outside the saved recovery plan", result.stderr)
        self.assertEqual(self.journal.read_bytes(), saved)
        self.assertTrue(set(events) <= {"health_pre"})

    def test_retry_rollback_preserves_a_plan_after_prior_unbind(self) -> None:
        (self.root / "dev/nvidiactl").unlink()
        (self.root / "service-state").write_text("inactive\n")
        result, events = self.run_case("core_rmmod_failure", unload_only=False)
        self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
        self.assertIn("unbind", events)
        self.assertFalse((self.driver / BDF).exists())
        saved = self.journal.read_bytes()
        result, events = self.run_case("holder_inspection_failure", unload_only=False)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse((self.driver / BDF).exists())
        self.assertEqual(self.journal.read_bytes(), saved)

    def test_successful_rollback_discards_the_original_snapshot(self) -> None:
        result, events = self.run_case("holder_inspection_failure")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("service_start", events)
        self.assertFalse(self.journal.exists())
        (self.root / "service-state").write_text("inactive\n")
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("service_start", events)
        self.assertEqual((self.root / "service-state").read_text(), "inactive\n")

    def test_check_reports_current_device_holder_without_stopping_the_service(self) -> None:
        node = self.root / "dev/nvidiactl"
        (self.root / "proc/123/fd/7").symlink_to(node)
        result, events = self.run_case("check", "--check")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("123 cuda-holder", result.stdout)
        self.assertIn(str(node), result.stdout)
        self.assertEqual(events, ["health_pre"])
        self.assert_bound(events)
        self.assertEqual((self.device / "prepare_reload").read_text(), "")

    def test_pre_unbind_failure_precedes_service_or_display_changes(self) -> None:
        self.load_display_modules()
        result, events = self.run_case("health_pre_unbind_failure")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(events, ["health_pre", "health_pre_unbind"])
        self.assert_bound(events)

    def test_inspection_failure_restores_service_without_preparing(self) -> None:
        result, events = self.run_case("holder_inspection_failure")
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot inspect device holders", result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind", "service_stop", "health_pre", "service_start"])
        self.assert_bound(events)

    def test_failed_preflight_does_not_prepare_or_stop_service(self) -> None:
        result, events = self.run_case("health_failure")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("health check failed", result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre"])
        self.assert_bound(events)


    def load_original_display(self) -> dict[str, dict[str, str]]:
        self.load_display_modules()
        expected = {
            "nvidia_rs_modeset": {"virtual_display": "1", "modeset_sysfs_compat": "0", "max_alloc_mb": "96"},
            "nvidia_rs_drm": {"modeset": "1", "fbdev": "0", "compat_drm_name": "1"},
        }
        for module, values in expected.items():
            parameters = self.root / "sys/module" / module / "parameters"
            parameters.mkdir()
            for key, value in values.items():
                parameters.joinpath(key).write_text(value + "\n")
        return expected

    def pending_reload(self, case: str = "prepare_failure") -> tuple[bytes, dict[str, dict[str, str]]]:
        expected = self.load_original_display()
        result, events = self.run_case(case, unload_only=False)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("service_stop", events)
        self.assertTrue(self.journal.is_file())
        saved = self.journal.read_bytes()
        plan = json.loads(saved)
        self.assertTrue(plan["persistence_active"])
        self.assertTrue(plan["modules"]["modeset"]["loaded"])
        self.assertTrue(plan["modules"]["drm"]["loaded"])
        self.assertEqual(self.journal.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.journal.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.journal.parent / "lock").stat().st_mode & 0o777, 0o600)
        return saved, expected

    def assert_original_restored(self, expected: dict[str, dict[str, str]]) -> None:
        self.assertFalse(self.journal.exists())
        self.assertEqual((self.root / "service-state").read_text(), "active\n")
        self.assertTrue((self.driver / BDF).is_symlink())
        for module, values in expected.items():
            for name, value in values.items():
                self.assertEqual((self.root / "sys/module" / module / "parameters" / name).read_text(), value + "\n")
        self.assertEqual({p.name for p in (self.root / "dev").iterdir() if re.fullmatch(r"nvidia(?:ctl|-uvm|-modeset|[0-9]+)", p.name)}, {"nvidiactl"})

    def recovery_after_prepare_failure(self, case: str) -> None:
        saved, expected = self.pending_reload(case)
        self.assertEqual((self.root / "service-state").read_text(), "inactive\n")
        self.assertFalse((self.root / "sys/module/nvidia_rs_drm").exists())
        self.assertFalse((self.root / "sys/module/nvidia_rs_modeset").exists())
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("health_pre_unbind", events)
        self.assertLess(events.index("prepare_complete"), events.index("unbind"))
        self.assert_original_plan(saved)
        self.assert_original_restored(expected)

    def test_second_invocation_recovers_original_state_after_frozen_failure(self) -> None:
        self.recovery_after_prepare_failure("prepare_failure")

    def test_second_invocation_recovers_original_state_after_prepare_timeout(self) -> None:
        self.recovery_after_prepare_failure("prepare_timeout")

    def test_second_invocation_recovers_when_core_is_already_absent(self) -> None:
        param = self.root / "sys/module/nvidia_rs/parameters/uvm_sysfs_compat"
        param.write_text("N\n")
        saved, expected = self.pending_reload("core_insmod_failure")
        self.assertFalse((self.root / "sys/module/nvidia_rs").exists())
        self.assertFalse((self.root / "dev/nvidiactl").exists())
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("prepare", events)
        self.assertNotIn("service_stop", events)
        self.assert_original_plan(saved)
        self.assert_original_restored(expected)
        self.assertEqual(param.read_text().strip(), "0")

    def test_explicit_uvm_setting_overrides_recovery_snapshot(self) -> None:
        param = self.root / "sys/module/nvidia_rs/parameters/uvm_sysfs_compat"
        param.write_text("N\n")
        saved, expected = self.pending_reload("core_insmod_failure")
        self.assertIs(json.loads(saved)["uvm_sysfs_compat"], False)
        result, _ = self.run_case("success", "uvm_sysfs_compat=1", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_original_restored(expected)
        self.assertEqual(param.read_text().strip(), "1")

    def test_normal_success_restores_the_original_active_service(self) -> None:
        expected = self.load_original_display()
        result, events = self.run_case("success", "dyndbg=func nv_rs_* +p", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertLess(events.index("service_stop"), events.index("service_start"))
        self.assertLess(events.index("service_start"), events.index("health_post"))
        self.assert_original_restored(expected)

        self.assertEqual((self.root / "sys/module/nvidia_rs/parameters/dyndbg").read_text(),
                         "func nv_rs_* +p\n")

    def test_original_inactive_service_is_not_started(self) -> None:
        (self.root / "service-state").write_text("inactive\n")
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("service_start", events)
        self.assertEqual((self.root / "service-state").read_text(), "inactive\n")
        self.assertFalse(json.loads((self.root / "first-origin.json").read_text())["persistence_active"])
        self.assertFalse(self.journal.exists())

    def recovery_after_restore_failure(self, case: str) -> None:
        saved, expected = self.pending_reload(case)
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("service_start", events)
        self.assert_original_plan(saved)
        self.assert_original_restored(expected)

    def test_service_start_failure_keeps_origin_for_the_next_invocation(self) -> None:
        self.recovery_after_restore_failure("service_start_failure")

    def test_start_success_without_active_service_keeps_origin(self) -> None:
        self.recovery_after_restore_failure("service_start_inactive")

    def test_post_health_failure_keeps_origin_for_the_next_invocation(self) -> None:
        self.recovery_after_restore_failure("post_health_failure")

    def test_restore_accepts_verified_native_major_control_node(self) -> None:
        result, events = self.run_case("native_major_restore", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("alias_bind", events)
        self.assertTrue((self.root / "dev/nvidiactl").exists())
        self.assertTrue((self.root / "native-major-active").exists())
        self.assertFalse(self.journal.exists())

    def test_reload_reconciles_caps_without_standard_aliases(self) -> None:
        self.create_restricted_cap()
        (self.root / "dev/nvidiactl").unlink()
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(events.count("caps_reconcile"), 1)
        self.assertNotIn("alias_unbind", events)
        self.assertNotIn("alias_bind", events)
        self.assert_restricted_cap()
        self.assertEqual(self.caps_arguments()[-1][:2], ["--reconcile-caps", "--only-removed"])
        self.assertTrue(self.caps_arguments()[-1][2].startswith("2:0400:9123:9124:"))
        for minor in (1, 4323):
            self.assertFalse((self.root / "dev/nvidia-caps" / f"nvidia-cap{minor}").exists())
        self.assertFalse(self.journal.exists())

    def test_empty_capability_snapshot_does_not_provision_defaults(self) -> None:
        caps = self.root / "dev/nvidia-caps"
        caps.mkdir()
        unrelated = self.root / "unrelated-capability"
        unrelated.write_text("external owner\n")
        link = caps / "nvidia-cap-extra"
        link.symlink_to(unrelated)
        inode = link.lstat().st_ino
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("caps_reconcile", events)
        self.assertEqual(self.caps_arguments()[-1], ["--reconcile-caps", "--only-removed"])
        self.assertEqual({path.name for path in caps.iterdir()}, {"nvidia-cap-extra"})
        self.assertEqual(link.lstat().st_ino, inode)
        self.assertEqual(unrelated.read_text(), "external owner\n")
        self.assertFalse(self.journal.exists())

    def test_capability_reconcile_failure_restores_aliases_and_keeps_origin(self) -> None:
        saved, expected = self.pending_reload("caps_reconcile_failure")
        self.assertTrue((self.root / "dev/nvidiactl").exists())
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_original_plan(saved)
        self.assert_original_restored(expected)

    def test_capability_nodes_are_removed_before_unregister_and_rebuilt_on_retry(self) -> None:
        self.create_restricted_cap()
        caps = self.root / "dev/nvidia-caps"
        for minor in (1, 4323):
            (caps / f"nvidia-cap{minor}").write_text(f"240:{minor}\n")
        result, events = self.run_case("core_insmod_failure", unload_only=False)
        self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
        self.assertLess(events.index("caps_unbind"), events.index("prepare"))
        self.assertLess(events.index("caps_unbind"), events.index("rmmod"))
        self.assertFalse(any(caps.iterdir()))
        self.assertFalse((self.root / "caps-registration").exists())
        self.assertTrue(self.journal.exists())
        plan = json.loads(self.journal.read_text())
        original_receipts = plan["capabilities"]["receipts"]
        self.assertFalse(plan["capabilities"]["cleanup_pending"])
        self.assertTrue(original_receipts[1].startswith("2:0400:9123:9124:"))
        result, _ = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for minor in (1, 2, 4323):
            self.assertEqual((caps / f"nvidia-cap{minor}").read_text(), f"241:{minor}\n")
        self.assert_restricted_cap()
        self.assertEqual(self.caps_arguments()[-1], ["--reconcile-caps", "--only-removed", *original_receipts])
        self.assertFalse(self.journal.exists())

    def test_capability_cleanup_failure_precedes_module_teardown(self) -> None:
        self.load_display_modules()
        result, events = self.run_case("caps_unbind_failure", unload_only=False)
        self.assertEqual(result.returncode, 8, result.stdout + result.stderr)
        self.assertTrue({"prepare", "alias_unbind", "rmmod_nvidia_rs_drm", "rmmod"}.isdisjoint(events))
        self.assertTrue((self.root / "dev/nvidiactl").exists())
        self.assertEqual((self.root / "service-state").read_text(), "active\n")
        self.assertFalse(self.journal.exists())

    def test_partial_capability_cleanup_restores_only_removed_nodes(self) -> None:
        self.create_restricted_cap()
        caps = self.root / "dev/nvidia-caps"
        result, events = self.run_case("caps_unbind_partial_failure", unload_only=False)
        self.assertEqual(result.returncode, 8, result.stdout + result.stderr)
        self.assert_restricted_cap(major=240)
        self.assertFalse((caps / "nvidia-cap1").exists())
        self.assertFalse((caps / "nvidia-cap4323").exists())
        self.assertIn("caps_restore", events)
        self.assertNotIn("caps_reconcile", events)
        self.assertTrue({"prepare", "alias_unbind", "rmmod"}.isdisjoint(events))
        self.assertEqual((self.root / "service-state").read_text(), "active\n")
        self.assertFalse(self.journal.exists())

    def test_foreign_capability_blocks_the_whole_cleanup_before_removal(self) -> None:
        owned = self.create_restricted_cap()
        foreign = owned.parent / "nvidia-cap1"
        foreign.write_text("999:1\n")
        before = [(path.stat().st_ino, path.read_bytes()) for path in (owned, foreign)]
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 8, result.stdout + result.stderr)
        self.assertEqual([(path.stat().st_ino, path.read_bytes()) for path in (owned, foreign)], before)
        self.assert_restricted_cap(major=240)
        self.assertTrue({"caps_restore", "caps_reconcile", "prepare", "alias_unbind", "rmmod"}.isdisjoint(events))
        self.assertEqual((self.root / "service-state").read_text(), "active\n")
        self.assertFalse(self.journal.exists())

    def test_capability_rollback_refuses_a_replacement_directory(self) -> None:
        caps = self.root / "dev/nvidia-caps"
        caps.mkdir()
        (caps / "nvidia-cap1").write_text("240:1\n")
        original = caps.stat().st_dev, caps.stat().st_ino
        result, events = self.run_case("caps_unbind_replaced_directory", unload_only=False)
        self.assertEqual(result.returncode, 8, result.stdout + result.stderr)
        self.assertNotEqual((caps.stat().st_dev, caps.stat().st_ino), original)
        self.assertEqual(list(caps.iterdir()), [])
        self.assertIn("caps_restore", events)
        self.assertTrue(self.journal.exists())
        self.assertIn("failed to restore removed capability", result.stderr)
        saved = self.journal.read_bytes()
        result, events = self.run_case("success", unload_only=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(events, [])
        self.assertEqual(self.journal.read_bytes(), saved)
        self.assertEqual(list(caps.iterdir()), [])

    def test_frozen_prepare_retry_preserves_original_capability_metadata(self) -> None:
        self.create_restricted_cap()
        result, events = self.run_case("prepare_timeout", unload_only=False)
        self.assertEqual(result.returncode, 124, result.stdout + result.stderr)
        self.assertLess(events.index("caps_unbind"), events.index("prepare"))
        plan = json.loads(self.journal.read_text())
        self.assertFalse(plan["capabilities"]["cleanup_pending"])
        self.assertTrue(plan["capabilities"]["receipts"][0].startswith("2:0400:9123:9124:"))
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap2").exists())
        result, _ = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_restricted_cap()
        self.assertFalse(self.journal.exists())

    def test_retry_cannot_replace_original_receipts_with_new_core_defaults(self) -> None:
        node = self.create_restricted_cap()
        result, _ = self.run_case("post_health_failure", unload_only=False)
        self.assertNotEqual(result.returncode, 0)
        self.assert_restricted_cap()
        receipts = json.loads(self.journal.read_text())["capabilities"]["receipts"]
        self.assertEqual(len(receipts), 1)
        # A subsequent udev pass may recreate this node with defaults. The
        # first receipt must remain authoritative across another full teardown.
        node.chmod(0o444)
        (self.root / "caps-owners.json").write_text(json.dumps({"2": [os.geteuid(), os.getegid()]}))
        result, _ = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_restricted_cap()
        final_receipts = self.caps_arguments()[-1][1:]
        self.assertIn(receipts[0], final_receipts)
        self.assertEqual(sum(token.startswith("2:") for token in final_receipts), 1)

    def test_retry_passes_original_directory_identity_before_helper_pin(self) -> None:
        self.create_restricted_cap()
        result, _ = self.run_case("post_health_failure", unload_only=False)
        self.assertNotEqual(result.returncode, 0)
        receipts = json.loads(self.journal.read_text())["capabilities"]["receipts"]
        expected = ":".join(receipts[0].split(":")[-2:])
        result, events = self.run_case("caps_replace_before_pin", unload_only=False)
        self.assertEqual(result.returncode, 8, result.stdout + result.stderr)
        self.assertIn(["--unbind-caps", "--expect-directory", expected], self.caps_arguments())
        replacement = self.root / "dev/nvidia-caps/nvidia-cap2"
        self.assertTrue(replacement.exists(), "replacement directory's node was deleted before identity verification")
        self.assertEqual(replacement.stat().st_ino, int((self.root / "replacement-cap-inode").read_text()))
        self.assertEqual(replacement.read_text(), "241:2\n")
        self.assertTrue({"prepare", "alias_unbind", "unbind", "rmmod", "caps_reconcile"}.isdisjoint(events))
        self.assertIn("service_start", events)
        saved = self.journal.read_bytes()
        self.assertEqual(json.loads(saved)["capabilities"]["receipts"], receipts)
        result, events = self.run_case("success", unload_only=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(events, [])
        self.assertEqual(self.journal.read_bytes(), saved)
        self.assertEqual(replacement.read_text(), "241:2\n")

    def test_unconfirmed_capability_cleanup_fences_the_next_invocation(self) -> None:
        self.create_restricted_cap()
        result, events = self.run_case("caps_unbind_interrupted", unload_only=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue({"prepare", "alias_unbind", "rmmod", "caps_restore", "caps_reconcile"}.isdisjoint(events))
        self.assertIn("alias_bind", events)
        self.assertIn("service_start", events)
        self.assertEqual((self.root / "service-state").read_text(), "active\n")
        saved = self.journal.read_bytes()
        self.assertTrue(json.loads(saved)["capabilities"]["cleanup_pending"])
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap2").exists())
        result, events = self.run_case("success", unload_only=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cleanup was interrupted", result.stderr)
        self.assertEqual(events, ["health_pre", "alias_bind", "health_pre", "service_start"])
        self.assertEqual(self.journal.read_bytes(), saved)
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap2").exists())

    def test_real_caps_helper_rm_signal_keeps_the_recovery_fence(self) -> None:
        # Reuse the existing actual-helper harness: its device files, command
        # replacements and predicates are all confined to another temp fixture.
        # This crosses the helper -> state boundary, catching accidental signal
        # normalization that a high-level fake helper cannot detect.
        import importlib.util
        from unittest import mock

        def load_module(name, path):
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module

        fixture_source = Path(os.environ.get(
            "NV_BIND_NODE_FIXTURE",
            SOURCE.parent.parent / "tests/offline/test_bind_dev_nodes_selection.py",
        ))
        node_tests = load_module("reload_real_caps_fixture", fixture_source)
        node_tests.SOURCE = Path(os.environ.get("NV_BIND_NODE_SCRIPT", SOURCE.with_name("bind_dev_nodes.sh")))
        nodes = node_tests.AliasSelectionTests()
        self.addCleanup(nodes.doCleanups)
        nodes.setUp()
        first = nodes.create_fake_char("nvidia-cap1", 240, 1, mode=0o400, uid=123, gid=456)
        interrupted = nodes.create_fake_char("nvidia-cap2", 240, 2, mode=0o400, uid=9123, gid=9124)
        first_receipt = nodes.receipt(1, mode=0o400, uid=123, gid=456)
        nodes.env["NODE_RM_UNLINK_SIGNAL"] = "nvidia-cap2"
        (nodes.root / "tools").mkdir()
        shutil.copyfile(nodes.script, nodes.root / "tools/bind_dev_nodes.sh")
        (nodes.root / "bin/bash").symlink_to(nodes.bash)
        uname = nodes.root / "bin/uname"
        uname.write_text('#!/bin/sh\n[ "$#" -eq 1 ] && [ "$1" = -r ] || exit 97\nprintf "fixture-kernel\\n"\n')
        uname.chmod(0o700)
        state_source = Path(os.environ.get("NV_RELOAD_STATE_HELPER", SOURCE.with_name("dev_reload_state.py")))
        state = load_module("reload_real_caps_state", state_source)
        state.OWNER_UID = os.geteuid()
        state.LIFECYCLE_DIR = nodes.root / "run/nvdriver-lifecycle"
        state.LIFECYCLE_DIR.mkdir(parents=True, mode=0o700)
        state.STATE_DIR = nodes.root / "run/nvidia-rs-dev-reload"
        state.STATE_DIR.mkdir(parents=True, mode=0o700)
        state.DEV_DIR = nodes.root / "dev"
        state.BOOT_ID = nodes.root / "boot-id"
        state.INSTALLED_HELPER = nodes.root / "usr/local/sbin/nvdriver-bind-dev-nodes"
        state.MANAGED_UNIT = nodes.root / "etc/systemd/system/nvdriver-devnodes.service"
        state.UNIT_SEARCH_DIRS = tuple(nodes.root / path for path in (
            "etc/systemd/system", "run/systemd/system", "usr/lib/systemd/system", "lib/systemd/system",
        ))
        state.BOOT_ID.write_text("00000000-1111-2222-3333-444444444444\n")
        lifecycle = os.open(state.LIFECYCLE_DIR / "lock", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        fcntl.flock(lifecycle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock = os.open(state.STATE_DIR / "lock", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        nodes.env["NV_RS_LIFECYCLE_LOCK_FD"] = str(lifecycle)
        nodes.env[state.LOCK_ENV] = str(lock)
        previous_directory = Path.cwd()
        try:
            with mock.patch.dict(os.environ, nodes.env, clear=True):
                os.chdir(nodes.root)
                state.create_plan(argparse.Namespace(
                    bdf=BDF, modeset="0", modeset_args="", drm="0", drm_args="", aliases="", persisted="0",
                ))
                with self.assertRaisesRegex(state.Refusal, "terminated without confirming complete receipts"):
                    state.unbind_capabilities(BDF)
                journal = state.STATE_DIR / "journal.json"
                saved = journal.read_bytes()
                capabilities = json.loads(saved)["capabilities"]
                self.assertEqual(capabilities, {"receipts": [first_receipt], "cleanup_pending": True})
                self.assertFalse(first.exists())
                self.assertFalse(interrupted.exists())
                self.assertFalse(nodes.calls("mknod"))
                commands = (nodes.root / "commands.jsonl").read_bytes()
                with self.assertRaisesRegex(state.Refusal, "cleanup was interrupted"):
                    state.unbind_capabilities(BDF)
                self.assertEqual(journal.read_bytes(), saved)
                self.assertEqual((nodes.root / "commands.jsonl").read_bytes(), commands)
        finally:
            os.chdir(previous_directory)
            os.close(lock)
            os.close(lifecycle)

    def test_invalid_capability_cleanup_output_never_authorizes_defaults(self) -> None:
        self.create_restricted_cap()
        result, events = self.run_case("caps_unbind_invalid_receipt", unload_only=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue({"prepare", "alias_unbind", "rmmod", "caps_restore", "caps_reconcile"}.isdisjoint(events))
        self.assertIn("service_start", events)
        self.assertEqual((self.root / "service-state").read_text(), "active\n")
        saved = self.journal.read_bytes()
        self.assertTrue(json.loads(saved)["capabilities"]["cleanup_pending"])
        self.assertFalse((self.root / "pwned").exists())
        result, events = self.run_case("success", unload_only=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(events, ["health_pre", "alias_bind", "health_pre", "service_start"])
        self.assertEqual(self.journal.read_bytes(), saved)

    def uncertain_caps_rollback(self, case: str) -> tuple[list[str], dict[str, dict[str, str]]]:
        self.create_restricted_cap()
        saved, expected = self.pending_reload("post_health_failure")
        original_receipts = json.loads(saved)["capabilities"]["receipts"]
        # The persisted plan may outlive a previous incomplete recovery. Its
        # saved display modules and alias remain independent of cap ownership.
        for module in ("nvidia_rs_modeset", "nvidia_rs_drm"):
            shutil.rmtree(self.root / "sys/module" / module)
        (self.root / "dev/nvidiactl").unlink()
        result, events = self.run_case(case, unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("insmod_nvidia_rs_modeset", events)
        self.assertIn("alias_bind", events)
        self.assertIn("service_start", events)
        self.assertEqual((self.root / "dev/nvidiactl").read_text(), "fixture alias\n")
        self.assertEqual((self.root / "service-state").read_text(), "active\n")
        self.assertTrue({"prepare", "alias_unbind", "unbind", "rmmod", "caps_restore", "caps_reconcile"}.isdisjoint(events))
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap2").exists())
        pending = self.journal.read_bytes()
        self.assert_original_plan(pending)
        self.assertEqual(json.loads(pending)["capabilities"], {
            "receipts": original_receipts, "cleanup_pending": True,
        })
        result, retry_events = self.run_case(case, unload_only=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("alias_bind", retry_events)
        self.assertIn("service_start", retry_events)
        self.assertTrue({"health_pre_unbind", "service_stop", "prepare", "alias_unbind", "unbind", "rmmod", "caps_unbind", "caps_restore", "caps_reconcile"}.isdisjoint(retry_events))
        self.assertEqual(self.journal.read_bytes(), pending)
        return events, expected

    def test_uncertain_receipts_restore_display_aliases_and_persistence_independently(self) -> None:
        events, expected = self.uncertain_caps_rollback("caps_unbind_invalid_receipt")
        self.assertLess(events.index("insmod_nvidia_rs_modeset"), events.index("insmod_nvidia_rs_drm"))
        self.assertLess(events.index("insmod_nvidia_rs_drm"), events.index("alias_bind"))
        self.assertLess(events.index("alias_bind"), events.index("service_start"))
        for module, parameters in expected.items():
            for name, value in parameters.items():
                self.assertEqual((self.root / "sys/module" / module / "parameters" / name).read_text(), value + "\n")

    def test_uncertain_receipts_still_restore_aliases_and_service_after_display_failure(self) -> None:
        events, _ = self.uncertain_caps_rollback("caps_invalid_receipt_modeset_failure")
        self.assertLess(events.index("insmod_nvidia_rs_modeset"), events.index("alias_bind"))
        self.assertLess(events.index("alias_bind"), events.index("service_start"))
        self.assertFalse((self.root / "sys/module/nvidia_rs_modeset").exists())
        self.assertFalse((self.root / "sys/module/nvidia_rs_drm").exists())

    def test_killed_receipt_state_process_skips_potentially_overlapping_restore(self) -> None:
        self.create_restricted_cap()
        result, events = self.run_case("caps_state_interrupted", unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertTrue(json.loads(self.journal.read_text())["capabilities"]["cleanup_pending"])
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap2").exists())
        self.assertTrue({"alias_bind", "service_start", "prepare", "caps_restore", "caps_reconcile", "rmmod"}.isdisjoint(events))
        self.assertEqual((self.root / "service-state").read_text(), "inactive\n")

    def test_uncertain_receipts_do_not_reopen_frozen_admission(self) -> None:
        self.create_restricted_cap()
        self.pending_reload("prepare_timeout")
        self.assertNotEqual((self.device / "prepare_reload_state").read_text(), "open\n")
        self.create_restricted_cap()
        result, events = self.run_case("caps_unbind_invalid_receipt", unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertTrue(json.loads(self.journal.read_text())["capabilities"]["cleanup_pending"])
        self.assertTrue({"insmod_nvidia_rs_modeset", "insmod_nvidia_rs_drm", "alias_bind", "service_start", "prepare", "caps_restore", "caps_reconcile"}.isdisjoint(events))
        self.assertEqual((self.root / "service-state").read_text(), "inactive\n")
        saved = self.journal.read_bytes()
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre"])
        self.assertEqual(self.journal.read_bytes(), saved)

    def pending_capability_recovery(self) -> tuple[bytes, dict[str, dict[str, str]]]:
        self.create_restricted_cap()
        original, expected = self.pending_reload("post_health_failure")
        for module in ("nvidia_rs_modeset", "nvidia_rs_drm"):
            shutil.rmtree(self.root / "sys/module" / module)
        (self.root / "dev/nvidiactl").unlink()
        result, events = self.run_case("caps_state_interrupted", unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertTrue({"alias_bind", "service_start", "insmod_nvidia_rs_modeset", "insmod_nvidia_rs_drm"}.isdisjoint(events))
        saved = self.journal.read_bytes()
        self.assert_original_plan(saved)
        self.assertEqual(json.loads(saved)["capabilities"], {
            "receipts": json.loads(original)["capabilities"]["receipts"],
            "cleanup_pending": True,
        })
        return saved, expected

    def assert_pending_recovery_scope(self, saved: bytes, events: list[str]) -> None:
        self.assertTrue({"health_pre_unbind", "health_post", "service_stop", "prepare", "alias_unbind", "unbind", "rmmod", "caps_unbind", "caps_restore", "caps_reconcile", "insmod_nvidia_rs"}.isdisjoint(events))
        self.assertEqual(self.journal.read_bytes(), saved)
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap2").exists())

    def test_pending_capability_retry_restores_original_plan_without_core_image_or_gpu_probe(self) -> None:
        saved, expected = self.pending_capability_recovery()
        (self.root / "kernel-open/nvidia_rs.ko").unlink()
        result, events = self.run_case("health_pre_unbind_failure", unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assert_pending_recovery_scope(saved, events)
        self.assertEqual(events, ["health_pre", "insmod_nvidia_rs_modeset", "insmod_nvidia_rs_drm", "alias_bind", "health_pre", "service_start"])
        for module, parameters in expected.items():
            for name, value in parameters.items():
                self.assertEqual((self.root / "sys/module" / module / "parameters" / name).read_text(), value + "\n")
        self.assertEqual((self.root / "dev/nvidiactl").read_text(), "fixture alias\n")
        self.assertEqual((self.root / "service-state").read_text(), "active\n")

    def test_pending_capability_retry_restores_aliases_and_service_without_display_image(self) -> None:
        saved, _ = self.pending_capability_recovery()
        for path in ("installed/nvidia_rs_modeset.ko.zst", "kernel-open/nvidia_rs_modeset.ko"):
            (self.root / path).unlink()
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("no usable rollback image", result.stderr)
        self.assertEqual(events, ["health_pre", "alias_bind", "health_pre", "service_start"])
        self.assert_pending_recovery_scope(saved, events)
        self.assertFalse((self.root / "sys/module/nvidia_rs_modeset").exists())
        self.assertFalse((self.root / "sys/module/nvidia_rs_drm").exists())
        self.assertEqual((self.root / "service-state").read_text(), "active\n")

    def test_pending_capability_check_is_read_only_and_preserves_the_fence(self) -> None:
        saved, _ = self.pending_capability_recovery()
        result, events = self.run_case("success", "--check", unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre"])
        self.assert_pending_recovery_scope(saved, events)
        self.assertFalse((self.root / "dev/nvidiactl").exists())
        self.assertEqual((self.root / "service-state").read_text(), "inactive\n")

    def test_pending_capability_retry_requires_live_core_original_binding_and_open_admission(self) -> None:
        saved, _ = self.pending_capability_recovery()
        for change in ("unbound", "not_live", "frozen", "changed_after_inspection"):
            with self.subTest(change=change):
                if change == "unbound":
                    (self.driver / BDF).unlink()
                elif change == "not_live":
                    (self.root / "sys/module/nvidia_rs/initstate").write_text("going\n")
                elif change == "frozen":
                    (self.device / "prepare_reload_state").write_text("frozen\n")
                case = "pending_admission_changed" if change == "changed_after_inspection" else "success"
                try:
                    result, events = self.run_case(case, unload_only=False)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertEqual(events, ["health_pre"])
                    self.assert_pending_recovery_scope(saved, events)
                    self.assertFalse((self.root / "dev/nvidiactl").exists())
                    self.assertEqual((self.root / "service-state").read_text(), "inactive\n")
                finally:
                    if change == "unbound":
                        (self.driver / BDF).symlink_to(self.device, target_is_directory=True)
                    (self.root / "sys/module/nvidia_rs/initstate").write_text("live\n")
                    (self.device / "prepare_reload_state").write_text("open\n")

    def test_pending_capability_retry_preserves_original_inactive_service(self) -> None:
        self.create_restricted_cap()
        (self.root / "service-state").write_text("inactive\n")
        result, _ = self.run_case("caps_state_interrupted", unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        saved = self.journal.read_bytes()
        self.assertFalse(json.loads(saved)["persistence_active"])
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "alias_bind"])
        self.assert_pending_recovery_scope(saved, events)
        self.assertEqual((self.root / "service-state").read_text(), "inactive\n")

    def test_legacy_journal_refuses_to_infer_missing_capability_permissions(self) -> None:
        saved, _ = self.pending_reload("core_insmod_failure")
        legacy = json.loads(saved)
        legacy["schema"] = 1
        del legacy["capabilities"]
        self.journal.write_text(json.dumps(legacy))
        original = self.journal.read_bytes()
        result, events = self.run_case("success", unload_only=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("legacy recovery journal has no capability permissions", result.stderr)
        self.assertEqual(events, [])
        self.assertEqual(self.journal.read_bytes(), original)

    def test_missing_uvm_source_restores_healthy_aliases_and_keeps_origin(self) -> None:
        self.create_restricted_cap()
        for alias in ("nvidia0", "nvidia-uvm"):
            (self.root / "dev" / alias).write_text("fixture alias\n")
        result, events = self.run_case("missing_uvm_source", unload_only=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(events.count("alias_bind"), 3)
        self.assertTrue((self.root / "dev/nvidiactl").exists())
        self.assertTrue((self.root / "dev/nvidia0").exists())
        self.assertFalse((self.root / "dev/nvidia-uvm").exists())
        self.assertIn("caps_reconcile", events)
        self.assert_restricted_cap()
        saved = self.journal.read_bytes()
        result, _ = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.root / "dev/nvidia-uvm").exists())
        self.assert_original_plan(saved)
        self.assertFalse(self.journal.exists())

    def test_partial_module_load_still_restores_healthy_device_nodes(self) -> None:
        self.create_restricted_cap()
        self.load_display_modules()
        result, events = self.run_case("modeset_insmod_failure", unload_only=False)
        self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
        self.assertTrue((self.root / "sys/module/nvidia_rs").exists())
        self.assertTrue((self.root / "dev/nvidiactl").exists())
        self.assertIn("caps_reconcile", events)
        self.assert_restricted_cap()
        self.assertTrue(self.journal.exists())

    def test_udev_failure_preserves_capability_metadata_for_retry(self) -> None:
        self.create_restricted_cap()
        result, events = self.run_case("udev_failure", unload_only=False)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("udev settle failed", result.stderr)
        self.assertNotIn("health_post", events)
        self.assertNotIn("service_start", events)
        self.assertTrue((self.root / "dev/nvidiactl").exists())
        self.assertIn("caps_reconcile", events)
        self.assert_restricted_cap()
        self.assertTrue(self.journal.exists())
        result, _ = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_restricted_cap()

    def test_failed_settle_with_failed_alias_restore_is_not_replay_ready(self) -> None:
        result, events = self.run_case("udev_and_alias_failure", unload_only=False)
        self.assertNotIn(result.returncode, (0, 3), result.stdout + result.stderr)
        self.assertIn("alias_bind", events)
        self.assertNotIn("health_post", events)
        self.assertTrue(self.journal.exists())

    def test_unrelated_child_exit3_is_not_replay_ready(self) -> None:
        result, events = self.run_case("core_insmod_exit3", unload_only=False)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("insmod_nvidia_rs", events)
        self.assertNotIn("health_post", events)
        self.assertTrue(self.journal.exists())

    def test_single_gpu_or_uvm_alias_is_restored_without_adding_other_aliases(self) -> None:
        for alias in ("nvidia0", "nvidia-uvm"):
            with self.subTest(alias=alias):
                for name in ("nvidiactl", "nvidia0", "nvidia-uvm"):
                    (self.root / "dev" / name).unlink(missing_ok=True)
                (self.root / "dev" / alias).write_text("fixture alias\n")
                result, _ = self.run_case("core_insmod_failure", unload_only=False)
                self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
                self.assertEqual(json.loads(self.journal.read_text())["aliases"], [alias])
                result, events = self.run_case("success", unload_only=False)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("alias_bind", events)
                actual = {p.name for p in (self.root / "dev").iterdir()
                          if re.fullmatch(r"nvidia(?:ctl|-uvm|-modeset|[0-9]+)", p.name)}
                self.assertEqual(actual, {alias})

    def test_partial_alias_bind_prunes_new_extras_and_allows_retry(self) -> None:
        (self.root / "dev/nvidiactl").unlink()
        (self.root / "dev/nvidia0").write_text("fixture alias\n")
        result, events = self.run_case("alias_bind_failure", unload_only=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("alias_bind", events)
        saved = self.journal.read_bytes()
        self.assertEqual({p.name for p in (self.root / "dev").iterdir() if re.fullmatch(r"nvidia(?:ctl|-uvm|-modeset|[0-9]+)", p.name)}, {"nvidia0"})
        result, _ = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.journal.exists())
        self.assert_original_plan(saved)
        self.assertEqual({p.name for p in (self.root / "dev").iterdir() if re.fullmatch(r"nvidia(?:ctl|-uvm|-modeset|[0-9]+)", p.name)}, {"nvidia0"})

    def test_check_does_not_replace_or_delete_a_pending_journal(self) -> None:
        saved, _ = self.pending_reload()
        result, events = self.run_case("success", "--check", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre"])
        self.assertEqual(self.journal.read_bytes(), saved)
        self.assertEqual((self.root / "service-state").read_text(), "inactive\n")

    def test_explicit_unload_completes_recovery_without_missing_images(self) -> None:
        self.pending_reload("core_insmod_failure")
        shutil.rmtree(self.root / "kernel-open")
        shutil.rmtree(self.root / "installed")
        result, events = self.run_case("success")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "alias_unbind"])
        self.assertFalse(self.journal.exists())
        self.assertFalse((self.root / "sys/module/nvidia_rs").exists())
        self.assertEqual((self.root / "service-state").read_text(), "inactive\n")

    def test_recovery_missing_image_fails_before_more_teardown(self) -> None:
        saved, _ = self.pending_reload()
        (self.root / "kernel-open/nvidia_rs_drm.ko").unlink()
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(events, [])
        self.assertEqual(self.journal.read_bytes(), saved)

    def test_unconfirmed_or_unrestorable_service_state_precedes_journal_and_teardown(self) -> None:
        for case in ("service_query_failure", "service_activity_failure", "service_transient", "masked_active", "missing_active"):
            with self.subTest(case=case):
                result, events = self.run_case(case, unload_only=False)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(events, ["health_pre", "health_pre_unbind"])
                self.assertFalse(self.journal.exists())
                self.assert_bound(events)
                self.assertEqual((self.root / "service-state").read_text(), "active\n")

    def test_inherited_journal_lock_fd_is_not_a_device_holder(self) -> None:
        (self.root / "proc/123/fd/7").symlink_to(self.journal.parent / "lock")
        result, events = self.run_case("success")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("rmmod", events)

    def test_invalid_journal_data_is_never_executed_or_replaced(self) -> None:
        saved, _ = self.pending_reload()
        valid = json.loads(saved)
        variants = []
        for field, value in (("schema", True), ("bdf", "0000:02:00.0"), ("boot_id", "wrong-boot"),
                             ("kernel_release", "other-kernel"), ("persistence_active", 1),
                             ("uvm_sysfs_compat", 1), ("uvm_sysfs_compat", "0"),
                             ("aliases", ["../escape"]), ("aliases", ["nvidiactl", "nvidiactl"])):
            changed = copy.deepcopy(valid)
            changed[field] = value
            variants.append(json.dumps(changed).encode())
        for field, value in (("loaded", 1), ("parameters", {"virtual_display": True}),
                             ("parameters", {"max_alloc_mb": -1}), ("parameters", {"virtual_display": 2}),
                             ("parameters", {"extra": "$(touch pwned)"})):
            changed = copy.deepcopy(valid)
            changed["modules"]["modeset"][field] = value
            variants.append(json.dumps(changed).encode())
        for capabilities in (
            {"receipts": [], "cleanup_pending": 1},
            {"receipts": "2:0400:0:0:1:1", "cleanup_pending": False},
            {"receipts": ["2:0400:0:0:1:1", "2:0400:0:0:1:1"], "cleanup_pending": False},
            {"receipts": ["2:0400:0:0:1:1", "1:0400:0:0:1:1"], "cleanup_pending": False},
            {"receipts": ["1:0400:0:0:1:1", "2:0400:0:0:1:2"], "cleanup_pending": False},
            {"receipts": ["2:400:0:0:1:1"], "cleanup_pending": False},
            {"receipts": ["2:0400:4294967295:0:1:1"], "cleanup_pending": False},
            {"receipts": ["2:0400:0:0:1:0"], "cleanup_pending": False},
            {"receipts": ["2:0400:0:0:18446744073709551616:1"], "cleanup_pending": False},
            {"receipts": ["2:0400:0:0:1:$(touch pwned)"], "cleanup_pending": False},
        ):
            changed = copy.deepcopy(valid)
            changed["capabilities"] = capabilities
            variants.append(json.dumps(changed).encode())
        changed = copy.deepcopy(valid)
        changed["command"] = "touch pwned"
        variants.extend([json.dumps(changed).encode(), saved.replace(b'"schema": 2', b'"schema": 2, "schema": 2'),
                         b'{"schema":1', b' ' * 16385, b'\xff', b'[' * 2000])
        for index, invalid in enumerate(variants):
            with self.subTest(index=index):
                self.journal.write_bytes(invalid)
                result, events = self.run_case("success", unload_only=False)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(events, [])
                self.assertEqual(self.journal.read_bytes(), invalid)
                self.assertFalse((self.root / "pwned").exists())

    def test_unsafe_journal_files_refuse_without_mutation_or_fifo_wait(self) -> None:
        saved, _ = self.pending_reload()
        for kind in ("mode", "symlink", "hardlink", "fifo"):
            with self.subTest(kind=kind):
                self.journal.unlink()
                outside = self.root / "untrusted-journal"
                outside.unlink(missing_ok=True)
                outside.write_bytes(saved)
                if kind == "mode":
                    self.journal.write_bytes(saved)
                    self.journal.chmod(0o666)
                elif kind == "symlink":
                    self.journal.symlink_to(outside)
                elif kind == "hardlink":
                    outside.chmod(0o600)
                    os.link(outside, self.journal)
                else:
                    os.mkfifo(self.journal, 0o600)
                before = time.monotonic()
                result, events = self.run_case("success", unload_only=False)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(events, [])
                self.assertLess(time.monotonic() - before, 3, "invalid journal must fail before blocking reads")
                self.assertEqual(outside.read_bytes(), saved)

    def test_unsafe_lock_and_state_directory_refuse_before_operations(self) -> None:
        self.journal.parent.mkdir(mode=0o700)
        lock = self.journal.parent / "lock"
        for kind in ("lock-mode", "lock-symlink", "directory-mode"):
            with self.subTest(kind=kind):
                lock.unlink(missing_ok=True)
                lock.write_text("")
                lock.chmod(0o600)
                self.journal.parent.chmod(0o700)
                if kind == "lock-mode":
                    lock.chmod(0o666)
                elif kind == "lock-symlink":
                    lock.unlink()
                    target = self.root / "untrusted-lock"
                    target.write_text("")
                    target.chmod(0o600)
                    lock.symlink_to(target)
                else:
                    self.journal.parent.chmod(0o755)
                result, events = self.run_case("success")
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(events, [])
                self.assertFalse(self.journal.exists())
        self.journal.parent.chmod(0o700)

    def start_blocked(self, case="block_service_stop") -> tuple[subprocess.Popen, int]:
        output = (self.root / "blocked-output").open("w")
        self.addCleanup(output.close)
        process = subprocess.Popen([str(self.root / "bin/sh"), "tools/dev_reload.sh"],
                                   cwd=self.root, env=self.environment(case),
                                   stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        def cleanup():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        self.addCleanup(cleanup)
        deadline = time.monotonic() + 8
        while not (self.root / "blocked-ready").exists():
            if process.poll() is not None or time.monotonic() > deadline:
                self.fail("blocked transaction did not start: " + (self.root / "blocked-output").read_text())
            time.sleep(0.02)
        group = os.getpgid(int((self.root / "blocked-pid").read_text()))
        def stop_group():
            (self.root / "release-block").touch()
            try:
                os.killpg(group, signal.SIGTERM)
            except ProcessLookupError:
                pass
            self.wait_for_lock_release()
        self.addCleanup(stop_group)
        (self.root / "events.jsonl").unlink()
        return process, group

    def assert_lock_held(self) -> None:
        for path in (self.root / "run/nvdriver-lifecycle/lock", self.journal.parent / "lock"):
            with self.subTest(lock=path.name, directory=path.parent.name):
                with path.open("rb") as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def wait_for_lock_release(self, *, done: Path | None = None) -> None:
        # A killed worker may remain as a zombie. Readiness is its completion
        # marker (when expected) plus an independently acquired lock, not PID
        # liveness or the supervisor's already-completed exit status.
        deadline = time.monotonic() + 5
        while True:
            available = True
            for path in (self.root / "run/nvdriver-lifecycle/lock", self.journal.parent / "lock"):
                with path.open("rb") as lock:
                    try:
                        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        available = False
            if available and (done is None or done.exists()):
                return
            if time.monotonic() > deadline:
                self.fail("worker did not complete and release both lifecycle and reload locks")
            time.sleep(0.02)

    def test_global_lock_blocks_another_bdf_until_the_first_transaction_exits(self) -> None:
        process, _ = self.start_blocked()
        self.assert_lock_held()
        env = self.environment("success")
        env["NV_RS_DEV_RELOAD_BDF"] = "0000:02:00.0"
        (self.device.parent / env["NV_RS_DEV_RELOAD_BDF"]).mkdir()
        second = subprocess.run([str(self.root / "bin/sh"), "tools/dev_reload.sh", "--unload-only"],
                                cwd=self.root, env=env, text=True, capture_output=True, timeout=5)
        self.assertEqual(second.returncode, 2, second.stdout + second.stderr)
        self.assertIn("another lifecycle or reload transaction", second.stderr)
        self.assertEqual(self.events(), [])
        self.assert_lock_held()
        (self.root / "release-block").touch()
        self.assertEqual(process.wait(timeout=8), 0, (self.root / "blocked-output").read_text())
        self.assertFalse(self.journal.exists())
        self.assertTrue((self.journal.parent / "lock").exists())

    def test_sigterm_supervisor_stops_body_and_keeps_original_plan(self) -> None:
        process, _ = self.start_blocked()
        saved = self.journal.read_bytes()
        process.terminate()
        self.assertEqual(process.wait(timeout=5), 128 + signal.SIGTERM)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.journal.read_bytes(), saved)
        self.assertEqual((self.root / "service-state").read_text(), "inactive\n")
        self.assertTrue((self.root / "sys/module/nvidia_rs").is_dir())
        self.wait_for_lock_release()
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("service_start", events)
        self.assertFalse(self.journal.exists())

    def test_sigterm_returns_promptly_while_real_timeout_worker_retains_lock(self) -> None:
        actual_timeout = shutil.which("timeout")
        self.assertIsNotNone(actual_timeout)
        timeout = self.root / "bin/timeout"
        timeout.unlink()
        timeout.symlink_to(actual_timeout)
        process, _ = self.start_blocked("block_service_stop_ignore_term")
        saved = self.journal.read_bytes()
        try:
            process.terminate()
            self.assertEqual(process.wait(timeout=3), 128 + signal.SIGTERM)
            self.assertFalse((self.root / "blocked-exited").exists())
            self.assertEqual(self.events(), [])
            self.assertEqual(self.journal.read_bytes(), saved)
            self.assert_lock_held()
            result, events = self.run_case("success", unload_only=False)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("another lifecycle or reload transaction", result.stderr)
            self.assertEqual(events, [])
            self.assert_lock_held()
        finally:
            (self.root / "release-block").touch()
        self.wait_for_lock_release(done=self.root / "blocked-exited")
        self.assertEqual(self.journal.read_bytes(), saved)
        # The live timeout was needed to exercise cancellation. Return to the
        # gate fixture for the next reload's emulated prepare sysfs side effect.
        timeout.unlink()
        timeout.symlink_to(self.root / "fixture.py")
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("service_start", events)
        self.assertFalse(self.journal.exists())

    def test_pending_capability_retry_waits_for_the_last_inherited_worker(self) -> None:
        self.create_restricted_cap()
        process, _ = self.start_blocked("block_caps_cleanup_ignore_term")
        saved = self.journal.read_bytes()
        self.assertTrue(json.loads(saved)["capabilities"]["cleanup_pending"])
        try:
            process.terminate()
            self.assertEqual(process.wait(timeout=3), 128 + signal.SIGTERM)
            self.assertFalse((self.root / "blocked-exited").exists())
            self.assert_lock_held()
            result, events = self.run_case("success", unload_only=False)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("another lifecycle or reload transaction", result.stderr)
            self.assertEqual(events, [])
            self.assertEqual(self.journal.read_bytes(), saved)
            self.assertEqual((self.root / "service-state").read_text(), "inactive\n")
            self.assert_lock_held()
        finally:
            (self.root / "release-block").touch()
        self.wait_for_lock_release(done=self.root / "blocked-exited")
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "alias_bind", "health_pre", "service_start"])
        self.assert_pending_recovery_scope(saved, events)
        self.assertEqual((self.root / "service-state").read_text(), "active\n")

    def state_command(self, action):
        return subprocess.run(
            [str(self.root / "bin/python3"), "tools/dev_reload_state.py", action],
            cwd=self.root, env=self.environment("success"), text=True,
            capture_output=True, timeout=5,
        )

    def write_lifecycle_scripts(self) -> None:
        for kind in ("install", "uninstall"):
            (self.root / (kind + ".sh")).write_text(
                '#!/bin/sh\n'
                '[ "$#" -eq 1 ] && [ "$1" = --nv-rs-lifecycle-locked ] || exit 97\n'
                'python3 tools/dev_reload_state.py check-lifecycle-lock || exit "$?"\n'
                f'fixture-step host {kind}\n'
            )

    def lifecycle_command(self, kind: str, *settings: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.root / "bin/python3"), "tools/dev_reload_state.py", "lifecycle", kind, *settings],
            cwd=self.root, env=self.environment("success"), text=True,
            capture_output=True, timeout=5,
        )

    def test_lifecycle_exclusion_is_acquired_before_the_reload_journal(self) -> None:
        state = self.load_state_module()
        state.OWNER_UID = os.geteuid()
        state.LIFECYCLE_DIR = self.root / "run/nvdriver-lifecycle"
        self.write_lifecycle_scripts()
        dfd, fd = state.acquire_lifecycle_lock()
        try:
            result, events = self.run_case("success")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("another lifecycle or reload transaction", result.stderr)
            self.assertEqual(events, [])
            self.assertFalse(self.journal.parent.exists())
            for kind in ("install", "uninstall"):
                result = self.lifecycle_command(kind)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("another lifecycle or reload transaction", result.stderr)
            self.assertEqual(self.events(), [])
            self.assertFalse((self.root / "host-ready").exists())
        finally:
            os.close(fd)
            os.close(dfd)
        result, events = self.run_case("check", "--check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.journal.exists())
        self.assertEqual(events, ["health_pre", "health_pre_unbind"])

    def test_killed_host_supervisor_leaves_reload_excluded_until_its_worker_exits(self) -> None:
        self.write_lifecycle_scripts()
        # Exercise the real Bash parent/worker lifetime. Only the fixed scripts
        # and every command they call are isolated fixture code.
        bash = shutil.which("bash")
        self.assertIsNotNone(bash)
        (self.root / "bin/bash").unlink()
        (self.root / "bin/bash").symlink_to(bash)
        output = (self.root / "host-output").open("w")
        self.addCleanup(output.close)
        process = subprocess.Popen(
            [str(self.root / "bin/python3"), "tools/dev_reload_state.py", "lifecycle", "install"],
            cwd=self.root, env=self.environment("block_host_ignore_term"),
            stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
        )
        def cleanup_host():
            (self.root / "release-host").touch()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
        self.addCleanup(cleanup_host)
        deadline = time.monotonic() + 5
        while not (self.root / "host-ready").exists():
            if process.poll() is not None or time.monotonic() > deadline:
                self.fail("host transaction did not start: " + (self.root / "host-output").read_text())
            time.sleep(0.02)
        self.assertEqual(stat.S_IMODE((self.root / "host-ready").stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE((self.root / "run/nvdriver-lifecycle").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.root / "run/nvdriver-lifecycle/lock").stat().st_mode), 0o600)
        self.assertEqual(self.events(), ["host_install"])
        (self.root / "events.jsonl").unlink()
        process.kill()
        self.assertEqual(process.wait(timeout=3), -signal.SIGKILL)
        try:
            result, events = self.run_case("success")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("another lifecycle or reload transaction", result.stderr)
            self.assertEqual(events, [])
            self.assertFalse(self.journal.parent.exists())
            with (self.root / "run/nvdriver-lifecycle/lock").open("rb") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.lifecycle_command("uninstall")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertEqual(self.events(), [])
        finally:
            (self.root / "release-host").touch()
        deadline = time.monotonic() + 5
        while True:
            available = False
            with (self.root / "run/nvdriver-lifecycle/lock").open("rb") as lock:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    available = True
                except BlockingIOError:
                    pass
            if available and (self.root / "host-exited").exists():
                break
            if time.monotonic() > deadline:
                self.fail("host worker did not release the inherited lifecycle lock")
            time.sleep(0.02)
        result, events = self.run_case("check", "--check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind"])

    def test_abandon_missing_obeys_an_independent_host_lifecycle_lock(self) -> None:
        saved, _ = self.pending_reload()
        (self.driver / BDF).unlink()
        shutil.rmtree(self.device)
        state = self.load_state_module()
        state.OWNER_UID = os.geteuid()
        state.LIFECYCLE_DIR = self.root / "run/nvdriver-lifecycle"
        dfd, fd = state.acquire_lifecycle_lock()
        try:
            result = self.state_command("abandon-missing")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("another lifecycle or reload transaction", result.stderr)
            self.assertEqual(self.journal.read_bytes(), saved)
        finally:
            os.close(fd)
            os.close(dfd)
        result = self.state_command("abandon-missing")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.journal.exists())

    def test_journal_descriptor_alone_cannot_authorize_a_state_command(self) -> None:
        from unittest import mock
        state = self.load_state_module()
        state.OWNER_UID = os.geteuid()
        state.STATE_DIR = self.journal.parent
        state.LIFECYCLE_DIR = self.root / "run/nvdriver-lifecycle"
        state.STATE_DIR.mkdir(mode=0o700)
        lock = os.open(state.STATE_DIR / "lock", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with mock.patch.dict(os.environ, {state.LOCK_ENV: str(lock)}, clear=True):
            with self.assertRaisesRegex(state.Refusal, "missing inherited lifecycle lock"):
                state.inherited_lock()
        self.assertFalse(state.LIFECYCLE_DIR.exists())

    def test_abandon_missing_refuses_a_present_saved_gpu(self) -> None:
        saved, _ = self.pending_reload()
        result = self.state_command("abandon-missing")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("still exists", result.stderr)
        self.assertEqual(self.journal.read_bytes(), saved)

    def test_abandon_missing_clears_only_a_valid_plan_for_an_absent_gpu(self) -> None:
        self.pending_reload()
        (self.driver / BDF).unlink()
        shutil.rmtree(self.device)
        result = self.state_command("abandon-missing")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(BDF, result.stdout)
        self.assertFalse(self.journal.exists())

    def test_abandon_missing_remains_available_for_a_valid_legacy_journal(self) -> None:
        saved, _ = self.pending_reload()
        legacy = json.loads(saved)
        legacy["schema"] = 1
        del legacy["capabilities"]
        self.journal.write_text(json.dumps(legacy))
        (self.driver / BDF).unlink()
        shutil.rmtree(self.device)
        result = self.state_command("abandon-missing")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.journal.exists())

    def test_abandon_missing_refuses_invalid_journal_and_active_transaction(self) -> None:
        process, _ = self.start_blocked()
        result = self.state_command("abandon-missing")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("another lifecycle or reload transaction", result.stderr)
        process.terminate()
        self.assertEqual(process.wait(timeout=5), 128 + signal.SIGTERM)
        self.wait_for_lock_release()
        saved = self.journal.read_bytes()
        self.journal.write_text('{"schema":1,"bdf":"../escape"}')
        result = self.state_command("abandon-missing")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertTrue(self.journal.exists())
        self.journal.write_bytes(saved)

    def test_gpu_only_recovery_preserves_an_unmounted_control_symlink(self) -> None:
        (self.root / "dev/nvidiactl").unlink()
        target = self.root / "unrelated-control"
        target.write_text("untouched\n")
        ctl = self.root / "dev/nvidiactl"
        ctl.symlink_to(target)
        link = ctl.lstat().st_ino
        (self.root / "dev/nvidia0").write_text("fixture alias\n")
        result, _ = self.run_case("prepare_failure", unload_only=False)
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertEqual(json.loads(self.journal.read_text())["aliases"], ["nvidia0"])
        result, _ = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(ctl.lstat().st_ino, link)
        self.assertEqual(os.readlink(ctl), str(target))
        self.assertEqual(target.read_text(), "untouched\n")
        self.assertFalse((self.root / "dev/nvidia-uvm").exists())

    def test_killed_supervisor_does_not_unlock_a_surviving_command(self) -> None:
        self.write_lifecycle_scripts()
        process, group = self.start_blocked()
        saved = self.journal.read_bytes()
        process.kill()
        self.assertEqual(process.wait(timeout=5), -signal.SIGKILL)
        self.assert_lock_held()
        result, events = self.run_case("success")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("another lifecycle or reload transaction", result.stderr)
        self.assertEqual(events, [])
        self.assert_lock_held()
        for kind in ("install", "uninstall"):
            result = self.lifecycle_command(kind)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("another lifecycle or reload transaction", result.stderr)
        self.assertFalse((self.root / "host-ready").exists())
        os.killpg(group, signal.SIGTERM)
        self.wait_for_lock_release()
        self.assertEqual(self.journal.read_bytes(), saved)
        self.assertEqual(self.events(), [])

    def load_state_module(self):
        import importlib.util
        path = Path(os.environ.get("NV_RELOAD_STATE_HELPER", SOURCE.with_name("dev_reload_state.py")))
        spec = importlib.util.spec_from_file_location("fork_state_contract", path)
        state = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(state)
        return state

    def configure_managed_service(self, **changes) -> tuple[Path, Path]:
        state = self.load_state_module()
        unit = self.root / "etc/systemd/system/nvdriver-devnodes.service"
        installed = self.root / "usr/local/sbin/nvdriver-bind-dev-nodes"
        unit.parent.mkdir(parents=True, exist_ok=True)
        installed.parent.mkdir(parents=True, exist_ok=True)
        unit.write_bytes(state.MANAGED_UNIT_BYTES)
        unit.chmod(0o644)
        installed.write_bytes((self.root / "tools/bind_dev_nodes.sh").read_bytes())
        installed.chmod(0o755)
        values = {"LoadState": "loaded", "ActiveState": "active", "SubState": "exited",
                  "MainPID": "0", "ControlPID": "0", "Job": "", "FragmentPath": str(unit),
                  "DropInPaths": "", "NeedDaemonReload": "no", "Type": "oneshot", "RemainAfterExit": "yes"}
        values.update(changes)
        (self.root / "managed-service.json").write_text(json.dumps(values))
        return unit, installed

    def test_legacy_installed_devnodes_helper_refuses_before_new_journal_or_host_changes(self) -> None:
        _, installed = self.configure_managed_service()
        installed.write_bytes(installed.read_bytes() + b"# old helper without recovery guard\n")
        before = installed.read_bytes()
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("installed device-node helper does not match", result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind"])
        self.assertFalse(self.journal.exists())
        self.assertEqual(installed.read_bytes(), before)
        self.assertEqual((self.root / "service-state").read_text(), "active\n")
        self.assert_bound(events)

    def test_legacy_devnodes_helper_refuses_existing_destructive_retry(self) -> None:
        result, _ = self.run_case("post_health_failure", unload_only=False)
        self.assertNotEqual(result.returncode, 0)
        saved = self.journal.read_bytes()
        unbind_before = (self.driver / "unbind").read_bytes()
        _, installed = self.configure_managed_service()
        installed.write_bytes(installed.read_bytes() + b"# legacy\n")
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("installed device-node helper does not match", result.stderr)
        self.assertEqual(events, ["health_pre", "health_pre_unbind"])
        self.assertEqual(self.journal.read_bytes(), saved)
        self.assertTrue((self.driver / BDF).is_symlink())
        self.assertTrue((self.root / "sys/module/nvidia_rs").is_dir())
        self.assertEqual((self.driver / "unbind").read_bytes(), unbind_before)

    def test_pending_independent_recovery_does_not_consult_or_run_legacy_devnodes_service(self) -> None:
        saved, _ = self.pending_capability_recovery()
        _, installed = self.configure_managed_service()
        installed.write_bytes(installed.read_bytes() + b"# legacy\n")
        queries = (self.root / "managed-service-queries.jsonl").read_bytes()
        result, events = self.run_case("success", unload_only=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("insmod_nvidia_rs_modeset", events)
        self.assertIn("insmod_nvidia_rs_drm", events)
        self.assertIn("alias_bind", events)
        self.assertIn("service_start", events)
        self.assertEqual((self.root / "managed-service-queries.jsonl").read_bytes(), queries)
        self.assert_pending_recovery_scope(saved, events)

    def test_known_managed_devnodes_service_and_masked_inactive_legacy_service_allow_reload(self) -> None:
        for masked in (False, True):
            with self.subTest(masked=masked):
                _, installed = self.configure_managed_service(**({
                    "LoadState": "masked", "ActiveState": "inactive", "SubState": "dead",
                } if masked else {}))
                if masked:
                    installed.write_bytes(installed.read_bytes() + b"# legacy but quiesced\n")
                result, events = self.run_case("success", unload_only=False)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("rmmod", events)
                self.assertFalse(self.journal.exists())

    def test_uninspectable_busy_or_custom_devnodes_service_refuses_before_snapshot(self) -> None:
        for case, changes, custom in (("devnodes_query_failure", {}, False),
                                      ("success", {"Job": "42"}, False),
                                      ("success", {}, True)):
            with self.subTest(case=case, changes=changes, custom=custom):
                unit, _ = self.configure_managed_service(**changes)
                if custom:
                    unit.write_bytes(unit.read_bytes() + b"# unknown installed contract\n")
                result, events = self.run_case(case, unload_only=False)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("back up and move its local", result.stderr)
                self.assertIn("Keep it masked throughout recovery", result.stderr)
                self.assertIn("restore the backed-up unit", result.stderr)
                self.assertEqual(events, ["health_pre", "health_pre_unbind"])
                self.assertFalse(self.journal.exists())
                self.assert_bound(events)

    def test_maximal_legal_journal_has_room_for_all_capability_receipts(self) -> None:
        from unittest import mock
        state = self.load_state_module()
        state.OWNER_UID = os.geteuid()
        state.LIFECYCLE_DIR = self.root / "run/nvdriver-lifecycle"
        state.LIFECYCLE_DIR.mkdir(mode=0o700)
        state.STATE_DIR = self.journal.parent
        state.BOOT_ID = self.root / "proc/sys/kernel/random/boot_id"
        state.STATE_DIR.mkdir(mode=0o700)
        lifecycle = os.open(state.LIFECYCLE_DIR / "lock", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        fcntl.flock(lifecycle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(os.close, lifecycle)
        lock = os.open(state.STATE_DIR / "lock", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(os.close, lock)
        maximum = (1 << 64) - 1
        owner = (1 << 32) - 2
        bdf = "ffffffff:ff:1f.7"
        boot = state.BOOT_ID.read_text().strip()
        # Every field reaches its validator's maximum encoded width. Astral
        # characters cost twelve JSON bytes each; aliases are 256 distinct
        # canonical ten-digit indices. False is the longer JSON boolean.
        kernel = "\U0010ffff" * 256
        data = {
            "schema": 2, "bdf": bdf, "boot_id": boot, "kernel_release": kernel,
            "modules": {
                "modeset": {"loaded": True, "parameters": {"virtual_display": 1, "modeset_sysfs_compat": 1, "max_alloc_mb": maximum}},
                "drm": {"loaded": True, "parameters": {"modeset": 1, "fbdev": 1, "compat_drm_name": 1}},
            },
            "aliases": sorted(f"nvidia{value}" for value in range(9999999744, 10000000000)),
            "persistence_active": False,
            "capabilities": {"receipts": [], "cleanup_pending": False},
        }
        with mock.patch.object(state, "command", return_value=subprocess.CompletedProcess(
                ["uname", "-r"], 0, stdout=kernel + "\n")) as uname, \
             mock.patch.dict(os.environ, {state.LOCK_ENV: str(lock), "NV_RS_LIFECYCLE_LOCK_FD": str(lifecycle)}):
            state.write_plan(data, bdf)
            before = self.journal.stat().st_size
            data["capabilities"]["receipts"] = [
                f"{minor}:7777:{owner}:{owner}:{maximum}:{maximum}" for minor in (1, 2, 4323)
            ]
            state.write_plan(data, bdf)
            after = self.journal.stat().st_size
            self.assertGreater(after, before)
            self.assertLessEqual(after, state.MAX_BYTES)
            self.assertEqual(state.read_plan(bdf, required=True), data)
            # Even a maximal plan must leave room for three cleanup receipts.
            self.assertGreaterEqual(state.MAX_BYTES - before, after - before)
            oversized_aliases = dict(data, aliases=sorted(data["aliases"] + ["nvidia9999999743"]))
            with self.assertRaisesRegex(state.Refusal, "invalid recovery alias list"):
                state.validate(oversized_aliases, bdf)
            uname.return_value.stdout = kernel + "x\n"
            with self.assertRaisesRegex(state.Refusal, "valid running kernel release"):
                state.identity(bdf)

    def test_installers_include_the_companion_state_helper(self) -> None:
        root = SOURCE.parent.parent
        for name in ("install.sh", "packaging/arch/build-release.sh"):
            content = root.joinpath(name).read_text()
            self.assertIn("dev_reload.sh dev_reload_state.py", content)



if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("script", nargs="?", type=Path, default=SOURCE)
    args = parser.parse_args()
    SOURCE = args.script.resolve()
    if not SOURCE.is_file():
        parser.error(f"production script not found: {SOURCE}")
    unittest.main(argv=[sys.argv[0]], verbosity=2)
