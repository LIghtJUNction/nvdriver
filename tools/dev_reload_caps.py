#!/usr/bin/env python3
"""Serialize development reloads and retain their original recovery state.

The immutable alias, display-parameter and persistence snapshot precedes host
changes. Capability cleanup receipts and its uncertainty fence are updated
without replacing that original snapshot.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile

OWNER_UID = 0
STATE_DIR = Path("/run/nvdriver-dev-reload-caps")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
DEV_DIR = Path("/dev/")
SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
LOCK_ENV = "NV_RS_DEV_RELOAD_CAPS_LOCK_FD"
MAX_BYTES = 8192
BDF = re.compile(r"[0-9a-f]{4,8}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]")
ALIAS = re.compile(r"nvidia(?:ctl|-uvm|-modeset|0|[1-9][0-9]{0,9})")
DISPLAY_PARAMETERS = {
    "modeset": ("virtual_display", "max_alloc_mb"),
    "drm": ("modeset", "fbdev", "compat_drm_name"),
}
CAP_RECEIPT = re.compile(
    r"(1|2|4323):([0-7]{4}):(0|[1-9][0-9]{0,9}):(0|[1-9][0-9]{0,9}):"
    r"(0|[1-9][0-9]{0,19}):([1-9][0-9]{0,19})"
)


class Refusal(Exception):
    pass


def require_root():
    if os.geteuid() != OWNER_UID:
        raise Refusal("reload state requires the root supervisor")


def check_stat(info, kind, mode):
    if not kind(info.st_mode) or info.st_uid != OWNER_UID or stat.S_IMODE(info.st_mode) != mode:
        raise Refusal("unsafe reload state owner, type or permissions")
    if kind is stat.S_ISREG and info.st_nlink != 1:
        raise Refusal("reload state must not have hard links")


def directory(create=False):
    require_root()
    if create:
        try:
            STATE_DIR.mkdir(mode=0o700)
        except FileExistsError:
            pass
    fd = os.open(STATE_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        check_stat(os.fstat(fd), stat.S_ISDIR, 0o700)
        return fd
    except BaseException:
        os.close(fd)
        raise


def inherited_lock():
    require_root()
    value = os.environ.get(LOCK_ENV, "")
    if not re.fullmatch(r"[0-9]{1,9}", value) or int(value) < 3:
        raise Refusal("missing inherited reload lock")
    fd = int(value)
    current = os.fstat(fd)
    check_stat(current, stat.S_ISREG, 0o600)
    directory_fd = directory()
    try:
        expected = os.stat("lock", dir_fd=directory_fd, follow_symlinks=False)
        check_stat(expected, stat.S_ISREG, 0o600)
        if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
            raise Refusal("inherited descriptor is not the reload lock")
        # A child shares its supervisor's open-file description. Never unlock it.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(directory_fd)
    return fd


def command(argv, *, capture=False, check=True):
    fd = inherited_lock()
    result = subprocess.run(argv, pass_fds=(fd,), text=True,
                            stdout=subprocess.PIPE if capture else None,
                            stderr=subprocess.PIPE if capture else None)
    if check and result.returncode:
        raise Refusal(f"command failed ({result.returncode}): {argv[0]}")
    return result


def identity(bdf):
    if not BDF.fullmatch(bdf):
        raise Refusal("invalid recovery BDF")
    boot = BOOT_ID.read_text().strip()
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot):
        raise Refusal("cannot read a valid boot ID")
    kernel = command(["uname", "-r"], capture=True).stdout.strip()
    if not kernel or len(kernel) > 256 or any(ord(c) < 33 or ord(c) == 127 for c in kernel):
        raise Refusal("cannot read a valid running kernel release")
    return bdf, boot, kernel


def keys(value, expected):
    if type(value) is not dict or set(value) != set(expected):
        raise Refusal("unexpected recovery journal fields")


def boolean(value):
    if type(value) is not bool:
        raise Refusal("recovery flag must be a JSON boolean")


def validate_original(original):
    keys(original, ("aliases", "persistence_active", "modeset", "drm"))
    aliases = original["aliases"]
    if type(aliases) is not list or len(aliases) > 1024 or any(
            type(alias) is not str or not ALIAS.fullmatch(alias) for alias in aliases):
        raise Refusal("invalid original device-alias snapshot")
    if aliases != sorted(set(aliases)):
        raise Refusal("original device aliases are not a canonical set")
    boolean(original["persistence_active"])
    for name, allowed in DISPLAY_PARAMETERS.items():
        module = original[name]
        keys(module, ("loaded", "parameters"))
        boolean(module["loaded"])
        parameters = module["parameters"]
        if type(parameters) is not dict or not set(parameters).issubset(allowed):
            raise Refusal("invalid original display parameters")
        if not module["loaded"] and parameters:
            raise Refusal("unloaded display module has saved parameters")
        for parameter, value in parameters.items():
            if type(value) is not str:
                raise Refusal("display parameter is not a string")
            if parameter == "max_alloc_mb":
                if not re.fullmatch(r"[0-9]{1,20}", value) or int(value) > (1 << 64) - 1:
                    raise Refusal("invalid numeric display parameter")
            elif value not in ("0", "1"):
                raise Refusal("invalid boolean display parameter")
    return original


def parse_parameters(value):
    parameters = {}
    for item in value.split():
        name, separator, setting = item.partition("=")
        if not separator or name in parameters:
            raise Refusal("invalid or duplicate display parameter")
        parameters[name] = setting
    return parameters


def validate_receipts(receipts):
    if type(receipts) is not list or len(receipts) > 3:
        raise Refusal("invalid capability receipt list")
    minors = []
    directories = set()
    for receipt in receipts:
        match = CAP_RECEIPT.fullmatch(receipt) if type(receipt) is str else None
        if match is None:
            raise Refusal("invalid capability removal receipt")
        minor, _mode, uid, gid, device, inode = match.groups()
        if max(int(uid), int(gid)) > (1 << 32) - 2 or max(int(device), int(inode)) > (1 << 64) - 1:
            raise Refusal("capability receipt number is out of range")
        minors.append(int(minor))
        directories.add((device, inode))
    if minors != sorted(set(minors)) or len(directories) > 1:
        raise Refusal("capability receipts are not a canonical single-directory set")
    return receipts


def validate(data, bdf):
    if type(data) is dict and type(data.get("schema")) is int and data["schema"] == 1:
        raise Refusal("legacy recovery journal has no original device snapshot; retain it for manual recovery")
    keys(data, ("schema", "bdf", "boot_id", "kernel_release", "receipts", "cleanup_pending", "original"))
    if type(data["schema"]) is not int or data["schema"] != 2:
        raise Refusal("unsupported capability recovery schema")
    if type(data["bdf"]) is not str or not BDF.fullmatch(data["bdf"]):
        raise Refusal("invalid saved recovery BDF")
    if (data["bdf"], data["boot_id"], data["kernel_release"]) != identity(bdf):
        raise Refusal("capability recovery belongs to a different BDF, boot or kernel")
    boolean(data["cleanup_pending"])
    validate_receipts(data["receipts"])
    validate_original(data["original"])
    return data


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Refusal("duplicate recovery journal key")
        result[key] = value
    return result


def read_plan(bdf, required=False):
    inherited_lock()
    dfd = directory()
    try:
        try:
            fd = os.open("journal.json", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
        except FileNotFoundError:
            if required:
                raise Refusal("recovery journal is missing")
            return None
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            check_stat(info, stat.S_ISREG, 0o600)
            if info.st_size > MAX_BYTES:
                raise Refusal("recovery journal is too large")
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise Refusal("recovery journal is too large")
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        return validate(data, bdf)
    finally:
        os.close(dfd)


def write_plan(data, bdf):
    validate(data, bdf)
    encoded = (json.dumps(data, sort_keys=True, indent=2) + "\n").encode()
    if len(encoded) > MAX_BYTES:
        raise Refusal("recovery snapshot is too large")
    dfd = directory()
    temporary = ".journal-" + secrets.token_hex(12)
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=dfd)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, "journal.json", src_dir_fd=dfd, dst_dir_fd=dfd)
        os.fsync(dfd)
    finally:
        try:
            os.unlink(temporary, dir_fd=dfd)
        except FileNotFoundError:
            pass
        os.close(dfd)


def capability_receipts(data):
    if data["cleanup_pending"]:
        raise Refusal("capability cleanup was interrupted before its receipts were confirmed; keeping the recovery journal")
    return data["receipts"]


def record_original(bdf, persisted, aliases, modeset_loaded, modeset_args, drm_loaded, drm_args):
    if any(flag not in ("0", "1") for flag in (persisted, modeset_loaded, drm_loaded)):
        raise Refusal("invalid original-state flag")
    names = aliases.split()
    if len(names) != len(set(names)):
        raise Refusal("duplicate original device alias")
    original = {
        "aliases": sorted(names), "persistence_active": persisted == "1",
        "modeset": {"loaded": modeset_loaded == "1", "parameters": parse_parameters(modeset_args)},
        "drm": {"loaded": drm_loaded == "1", "parameters": parse_parameters(drm_args)},
    }
    validate_original(original)
    # An existing plan remains authoritative even when a retry sees a degraded
    # host. Never replace the first snapshot or its original receipt metadata.
    if read_plan(bdf) is not None:
        return
    saved_bdf, boot, kernel = identity(bdf)
    write_plan({"schema": 2, "bdf": saved_bdf, "boot_id": boot, "kernel_release": kernel,
                "receipts": [], "cleanup_pending": False, "original": original}, bdf)


def print_original_plan(data):
    original = data["original"]
    print(int(data["cleanup_pending"]))
    print(int(original["persistence_active"]))
    print(" ".join(original["aliases"]))
    for name, allowed in DISPLAY_PARAMETERS.items():
        module = original[name]
        print(int(module["loaded"]))
        print(" ".join(f"{key}={module['parameters'][key]}"
                       for key in allowed if key in module["parameters"]))


def check_capability_directory(receipts):
    if not receipts:
        return
    expected = tuple(map(int, receipts[0].split(":")[-2:]))
    current = (DEV_DIR / "nvidia-caps").lstat()
    if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != expected:
        raise Refusal("capability directory was replaced since its original removal")


def unbind_capabilities(bdf):
    data = read_plan(bdf, required=True)
    saved = capability_receipts(data)
    check_capability_directory(saved)
    # Fence an interrupted state-helper transaction before invoking cleanup.
    # This does not make each external unlink/receipt pair atomic; an abnormal
    # helper exit or interrupted receipt persistence must leave uncertainty
    # durable so that a later invocation cannot infer missing permissions.
    data["cleanup_pending"] = True
    write_plan(data, bdf)
    arguments = ["bash", "tools/bind_dev_nodes.sh", "--unbind-caps"]
    if saved:
        # The helper must compare after pinning its working directory, before
        # deleting anything. The earlier check alone cannot close that race.
        arguments += ["--expect-directory", ":".join(saved[0].split(":")[-2:])]
    result = command(arguments, capture=True, check=False)
    if result.stderr:
        sys.stderr.write(result.stderr)
    if len(result.stdout) > 4096:
        raise Refusal("capability cleanup returned too much receipt data")
    removed = validate_receipts(result.stdout.splitlines())
    if saved and removed and saved[0].split(":")[-2:] != removed[0].split(":")[-2:]:
        raise Refusal("new capability receipts refer to a different directory")
    # The earliest receipt is authoritative. Nodes recreated by a later core
    # must never replace the original restrictions with their default metadata.
    combined = {receipt.split(":", 1)[0]: receipt for receipt in saved}
    for receipt in removed:
        combined.setdefault(receipt.split(":", 1)[0], receipt)
    receipts = [combined[minor] for minor in sorted(combined, key=int)]
    validate_receipts(receipts)
    data["receipts"] = receipts
    if result.returncode < 0 or result.returncode >= 128:
        write_plan(data, bdf)
        raise Refusal("capability cleanup terminated without confirming complete receipts")
    # A normal helper failure still reports every completed deletion. Persist
    # that partial set before allowing the shell to attempt safe rollback.
    data["cleanup_pending"] = False
    write_plan(data, bdf)
    return result.returncode


def clear_plan(bdf):
    data = read_plan(bdf)
    if data is None:
        return
    check_capability_directory(capability_receipts(data))
    dfd = directory()
    try:
        os.unlink("journal.json", dir_fd=dfd)
        os.fsync(dfd)
    finally:
        os.close(dfd)


def supervise(args):
    require_root()
    if not BDF.fullmatch(args.bdf):
        raise Refusal("invalid reload BDF")
    os.umask(0o077)
    dfd = directory(create=True)
    fd = None
    commands = None
    try:
        fd = os.open("lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=dfd)
        check_stat(os.fstat(fd), stat.S_ISREG, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refusal("another reload transaction is still running")
        # sudo normally closes inherited descriptors. This private exec-only
        # shim preserves the lock in the already-root transaction's descendants.
        commands = Path(tempfile.mkdtemp(prefix="commands-", dir=STATE_DIR))
        shim = commands / "sudo"
        shim.write_text("#!/bin/sh\n"
                        "while [ \"$#\" -gt 0 ]; do case \"$1\" in -n|--) shift ;; *) break ;; esac; done\n"
                        "[ \"$#\" -gt 0 ] || exit 2\n"
                        "case \"$1\" in -*) exit 2 ;; esac\n"
                        "exec \"$@\"\n")
        shim.chmod(0o700)
        env = dict(os.environ)
        env[LOCK_ENV] = str(fd)
        env["NV_RS_DEV_RELOAD_BDF"] = args.bdf
        if args.cuda_libdir:
            env["NV_RS_CUDA_LIBDIR"] = args.cuda_libdir
        else:
            env.pop("NV_RS_CUDA_LIBDIR", None)
        env["PATH"] = str(commands) + os.pathsep + SYSTEM_PATH
        arguments = args.arguments
        if arguments[:1] == ["--"]:
            arguments = arguments[1:]
        script = Path(__file__).resolve().with_name("dev_reload.sh")
        child = None
        interrupted = 0

        def forward(signum, _frame):
            nonlocal interrupted
            interrupted = interrupted or signum
            if child is not None and child.poll() is None:
                try:
                    os.killpg(child.pid, signum)
                except ProcessLookupError:
                    pass

        signals = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
        previous = {item: signal.signal(item, forward) for item in signals}
        try:
            child = subprocess.Popen(["sh", str(script), "--nv-rs-caps-locked", *arguments],
                                     cwd=script.parent.parent, env=env, pass_fds=(fd,),
                                     start_new_session=True)
            if interrupted:
                forward(interrupted, None)
            result = child.wait()
            if interrupted:
                # The shell has exited, so return cancellation promptly. The
                # finally block closes only our descriptor, without LOCK_UN:
                # any wedged descendant keeps the shared lock until it exits.
                return 128 + interrupted
            return result if result >= 0 else 128 - result
        finally:
            for item, handler in previous.items():
                signal.signal(item, handler)
    finally:
        if commands is not None:
            (commands / "sudo").unlink(missing_ok=True)
            commands.rmdir()
        if fd is not None:
            os.close(fd)
        os.close(dfd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run")
    run.add_argument("bdf")
    run.add_argument("cuda_libdir")
    run.add_argument("arguments", nargs=argparse.REMAINDER)
    sub.add_parser("check-lock")
    load = sub.add_parser("load")
    load.add_argument("bdf")
    load.add_argument("--check-directory", action="store_true")
    for action in ("plan", "unbind-caps", "clear"):
        sub.add_parser(action).add_argument("bdf")
    record = sub.add_parser("record")
    for name in ("bdf", "persisted", "aliases", "modeset_loaded", "modeset_args", "drm_loaded", "drm_args"):
        record.add_argument(name)
    args = parser.parse_args()
    try:
        if args.action == "run":
            return supervise(args)
        inherited_lock()
        if args.action == "load":
            data = read_plan(args.bdf)
            if data is not None:
                receipts = capability_receipts(data)
                if args.check_directory:
                    check_capability_directory(receipts)
                print(" ".join(receipts))
        elif args.action == "unbind-caps":
            return unbind_capabilities(args.bdf)
        elif args.action == "record":
            record_original(args.bdf, args.persisted, args.aliases, args.modeset_loaded,
                            args.modeset_args, args.drm_loaded, args.drm_args)
        elif args.action == "plan":
            data = read_plan(args.bdf)
            if data is not None:
                print_original_plan(data)
        elif args.action == "clear":
            clear_plan(args.bdf)
        return 0
    except (Refusal, OSError, ValueError, UnicodeError, RecursionError) as error:
        print(f"reload capability recovery refused: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
