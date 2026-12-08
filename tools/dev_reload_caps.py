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
import shutil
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
LEGACY_DIR = Path("/run/nvidia-rs-dev-reload")
LEGACY_LOCK_ENV = "NV_RS_DEV_RELOAD_LOCK_FD"
LIFECYCLE_DIR = Path("/run/nvdriver-lifecycle")
LIFECYCLE_LOCK_ENV = "NV_RS_LIFECYCLE_LOCK_FD"
LIFECYCLE_SETTINGS = {
    "install": frozenset(("KREL", "STANDALONE_DESKTOP", "LOAD_DESKTOP_KMS", "BUILD_BRIDGES",
                          "BIND_DEV_NODES", "CONFIGURE_MODPROBE", "CONFIGURE_UDEV", "UNLOAD_STOCK",
                          "EXTRACT_FIRMWARE", "MODPROBE_ARGS")),
    "uninstall": frozenset(("UNLOAD", "REMOVE_FIRMWARE")),
}
MAX_BYTES = 8192
INSTALLED_HELPER = Path("/usr/local/sbin/nvdriver-bind-dev-nodes")
MANAGED_UNIT = Path("/etc/systemd/system/nvdriver-devnodes.service")
UNIT_SEARCH_DIRS = tuple(Path(path) for path in (
    "/etc/systemd/system", "/run/systemd/system", "/usr/lib/systemd/system", "/lib/systemd/system",
))
# Keep this exact contract in sync with the unit emitted by install.sh. Checking
# the known fragment avoids interpreting arbitrary systemd Exec* command text.
MANAGED_UNIT_BYTES = b"""[Unit]
Description=Bind-mount nvidia_rs character devices onto /dev/nvidia*
After=systemd-modules-load.service systemd-udev-trigger.service
Before=docker.service containerd.service nvidia-cdi-refresh.service nvidia-persistenced.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStartPre=/bin/sh -c 'for i in $(seq 1 60); do [ -c /dev/nvidia-rs-rmapi-ctl ] && exit 0; sleep 1; done; exit 1'
ExecStart=/usr/local/sbin/nvdriver-bind-dev-nodes --bind
ExecStop=/usr/local/sbin/nvdriver-bind-dev-nodes --unbind

[Install]
WantedBy=multi-user.target
"""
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


def secure_directory(path, create=False):
    require_root()
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        check_stat(os.fstat(fd), stat.S_ISDIR, 0o700)
        return fd
    except BaseException:
        os.close(fd)
        raise


def directory(create=False):
    return secure_directory(STATE_DIR, create)


def inherited_named_lock(path, variable, label):
    require_root()
    value = os.environ.get(variable, "")
    if not re.fullmatch(r"[0-9]{1,9}", value) or int(value) < 3:
        raise Refusal(f"missing inherited {label} lock")
    fd = int(value)
    current = os.fstat(fd)
    check_stat(current, stat.S_ISREG, 0o600)
    dfd = secure_directory(path)
    try:
        expected = os.stat("lock", dir_fd=dfd, follow_symlinks=False)
        check_stat(expected, stat.S_ISREG, 0o600)
        if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
            raise Refusal(f"inherited descriptor is not the {label} lock")
        # Never unlock an inherited open-file description.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(dfd)
    return fd


def inherited_lifecycle_lock():
    return inherited_named_lock(LIFECYCLE_DIR, LIFECYCLE_LOCK_ENV, "lifecycle")


def acquire_named_lock(path, label, busy_message):
    dfd = secure_directory(path, create=True)
    fd = None
    try:
        fd = os.open("lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=dfd)
        current = os.fstat(fd)
        check_stat(current, stat.S_ISREG, 0o600)
        expected = os.stat("lock", dir_fd=dfd, follow_symlinks=False)
        check_stat(expected, stat.S_ISREG, 0o600)
        if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
            raise Refusal(f"{label} lock changed while opening it")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refusal(busy_message)
        return dfd, fd
    except BaseException:
        if fd is not None:
            os.close(fd)
        os.close(dfd)
        raise


def acquire_lifecycle_lock():
    # Install/uninstall/reload all acquire this first.
    return acquire_named_lock(LIFECYCLE_DIR, "lifecycle",
                              "another lifecycle or reload transaction is still running")


def inherited_lock():
    inherited_lifecycle_lock()
    fd = inherited_named_lock(STATE_DIR, LOCK_ENV, "reload")
    legacy_fd = inherited_named_lock(LEGACY_DIR, LEGACY_LOCK_ENV, "legacy reload")
    return fd, legacy_fd


def command(argv, *, capture=False, check=True):
    lifecycle_fd = inherited_lifecycle_lock()
    fd, legacy_fd = inherited_lock()
    result = subprocess.run(argv, pass_fds=(lifecycle_fd, fd, legacy_fd), text=True,
                            stdout=subprocess.PIPE if capture else None,
                            stderr=subprocess.PIPE if capture else None)
    if check and result.returncode:
        raise Refusal(f"command failed ({result.returncode}): {argv[0]}")
    return result


def trusted_file_bytes(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != OWNER_UID
                or stat.S_IMODE(info.st_mode) & 0o022 or info.st_nlink != 1
                or info.st_size > 1024 * 1024):
            raise Refusal("unsafe managed device-node service file")
        data = stream.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise Refusal("managed device-node service file is too large")
        return data


def managed_service_markers():
    paths = [INSTALLED_HELPER]
    for directory in UNIT_SEARCH_DIRS:
        paths.extend((directory / MANAGED_UNIT.name, directory / (MANAGED_UNIT.name + ".d")))
    for path in paths:
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        return True
    return False


def check_managed_service():
    """Require the managed provisioner to honor journals, or be quiesced."""
    inherited_lock()
    guidance = ("update the installed nvdriver device-node helper and managed unit, "
                "or first confirm nvdriver-devnodes.service is inactive, back up and move its local "
                "/etc/systemd/system/nvdriver-devnodes.service file outside systemd's unit search paths, "
                "then run 'systemctl mask nvdriver-devnodes.service' and 'systemctl daemon-reload'. "
                "Keep it masked throughout recovery. After recovery, run 'systemctl unmask "
                "nvdriver-devnodes.service', restore the backed-up unit, run 'systemctl daemon-reload', "
                "and start the service only when ready")
    if shutil.which("systemctl") is None:
        if not managed_service_markers():
            return
        raise Refusal("cannot inspect managed device-node provisioning; " + guidance)
    properties = ("LoadState", "ActiveState", "SubState", "MainPID", "ControlPID", "Job",
                  "FragmentPath", "DropInPaths", "NeedDaemonReload", "Type", "RemainAfterExit")
    result = command(["systemctl", "show", "--no-pager", "--all",
                      *("--property=" + name for name in properties), "--", MANAGED_UNIT.name],
                     capture=True, check=False)
    if result.returncode or len(result.stdout) > 16384:
        raise Refusal("cannot inspect managed device-node service; " + guidance)
    values = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if not separator or key not in properties or key in values:
            raise Refusal("unexpected managed device-node service state; " + guidance)
        values[key] = value
    if set(values) != set(properties):
        raise Refusal("incomplete managed device-node service state; " + guidance)
    if (values["MainPID"] != "0" or values["ControlPID"] != "0"
            or values["Job"] not in ("", "0") or values["NeedDaemonReload"] != "no"):
        raise Refusal("managed device-node service is not settled; " + guidance)
    inactive = (values["ActiveState"], values["SubState"]) == ("inactive", "dead")
    if values["LoadState"] == "not-found" and inactive and not managed_service_markers():
        return
    if values["LoadState"] == "masked" and inactive:
        return
    if (values["LoadState"] != "loaded"
            or not (inactive or (values["ActiveState"], values["SubState"]) == ("active", "exited"))
            or values["Type"] != "oneshot" or values["RemainAfterExit"] != "yes"
            or values["FragmentPath"] != str(MANAGED_UNIT) or values["DropInPaths"]):
        raise Refusal("unrecognized managed device-node service contract; " + guidance)
    source = Path(__file__).resolve().with_name("bind_dev_nodes.sh")
    try:
        installed_unit = trusted_file_bytes(MANAGED_UNIT)
        installed_helper = trusted_file_bytes(INSTALLED_HELPER)
        current_helper = source.read_bytes()
    except (OSError, Refusal) as error:
        raise Refusal(f"cannot verify managed device-node deployment ({error}); {guidance}") from error
    if installed_unit != MANAGED_UNIT_BYTES:
        raise Refusal("managed device-node unit differs from install.sh; " + guidance)
    if installed_helper != current_helper:
        raise Refusal("installed device-node helper does not match this recovery-aware checkout; " + guidance)


def persistence_state():
    """Read a stable service state without interpreting a query error as off."""
    inherited_lock()
    if shutil.which("systemctl") is None:
        return False
    properties = ("LoadState", "ActiveState")
    result = command(["systemctl", "show", "--no-pager", "--all",
                      *("--property=" + name for name in properties), "--", "nvidia-persistenced.service"],
                     capture=True, check=False)
    if result.returncode or len(result.stdout) > 4096:
        raise Refusal("cannot inspect the original persistence service state")
    values = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if not separator or key not in properties or key in values:
            raise Refusal("unexpected persistence service state")
        values[key] = value
    if set(values) != set(properties):
        raise Refusal("incomplete persistence service state")
    if values["LoadState"] in ("not-found", "masked") and values["ActiveState"] == "inactive":
        return False
    if values["LoadState"] == "loaded" and values["ActiveState"] in ("active", "inactive", "failed"):
        return values["ActiveState"] == "active"
    raise Refusal("persistence service state is unsupported or not settled")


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
    expected = {"aliases", "persistence_active", "modeset", "drm"}
    # Accept existing schema-2 snapshots without the newly captured flag.
    if type(original) is dict and "uvm_sysfs_compat" in original:
        expected.add("uvm_sysfs_compat")
        boolean(original["uvm_sysfs_compat"])
    keys(original, expected)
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


def encode_plan(data):
    return (json.dumps(data, sort_keys=True, indent=2) + "\n").encode()


def require_receipt_capacity(data):
    # Every accepted original snapshot must still fit after all three possible
    # removals, including the longest metadata permitted by receipt validation.
    maximum = "7777:4294967294:4294967294:18446744073709551615:18446744073709551615"
    reserved = dict(data, cleanup_pending=False,
                    receipts=[f"{minor}:{maximum}" for minor in (1, 2, 4323)])
    if len(encode_plan(reserved)) > MAX_BYTES:
        raise Refusal("recovery snapshot leaves insufficient space for capability receipts")


def write_plan(data, bdf):
    validate(data, bdf)
    encoded = encode_plan(data)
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


def record_original(bdf, persisted, aliases, modeset_loaded, modeset_args, drm_loaded, drm_args,
                    uvm_sysfs_compat="unknown"):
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
    if uvm_sysfs_compat not in ("0", "1", "unknown"):
        raise Refusal("invalid original UVM sysfs compatibility flag")
    if uvm_sysfs_compat != "unknown":
        original["uvm_sysfs_compat"] = uvm_sysfs_compat == "1"
    validate_original(original)
    # An existing plan remains authoritative even when a retry sees a degraded
    # host. Never replace the first snapshot or its original receipt metadata.
    if read_plan(bdf) is not None:
        return
    saved_bdf, boot, kernel = identity(bdf)
    data = {"schema": 2, "bdf": saved_bdf, "boot_id": boot, "kernel_release": kernel,
            "receipts": [], "cleanup_pending": False, "original": original}
    require_receipt_capacity(data)
    check_managed_service()
    write_plan(data, bdf)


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
    print(int(original["uvm_sysfs_compat"]) if "uvm_sysfs_compat" in original else "unknown")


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
    # Recheck older, already-written plans before any unlink. They may predate
    # the capacity reservation enforced when accepting a fresh snapshot.
    require_receipt_capacity(data)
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


def supervised_environment():
    env = dict(os.environ)
    excluded = {"BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "CDPATH", "GLOBIGNORE", "PS4", "IFS",
                "PERL5LIB", "PERL5OPT", "RUBYOPT", "RUBYLIB", "NODE_OPTIONS",
                "NV_RS_DEV_RELOAD_CAPS_LOCK_FD", "NV_RS_DEV_RELOAD_LOCK_FD", LIFECYCLE_LOCK_ENV}
    excluded.update(*LIFECYCLE_SETTINGS.values())
    for name in tuple(env):
        if name in excluded or name.startswith(("BASH_FUNC_", "PYTHON", "LD_")):
            env.pop(name)
    return env


def run_supervised_command(arguments, env, descriptors, cwd, *, umask=-1):
    commands = None
    try:
        # sudo normally closes inherited descriptors. This private exec-only
        # shim preserves transaction locks in already-root descendants. Lifecycle-only
        # callers hold no device-node lock, so their helper/ExecStop can take it.
        commands = Path(tempfile.mkdtemp(prefix="commands-", dir=LIFECYCLE_DIR))
        shim = commands / "sudo"
        shim.write_text("#!/bin/sh\n"
                        "while [ \"$#\" -gt 0 ]; do case \"$1\" in -n|--) shift ;; *) break ;; esac; done\n"
                        "[ \"$#\" -gt 0 ] || exit 2\n"
                        "case \"$1\" in -*) exit 2 ;; esac\n"
                        "exec \"$@\"\n")
        shim.chmod(0o700)
        env["PATH"] = str(commands) + os.pathsep + SYSTEM_PATH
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
            child = subprocess.Popen(arguments, cwd=cwd, env=env, pass_fds=descriptors, umask=umask,
                                     start_new_session=True)
            if interrupted:
                forward(interrupted, None)
            result = child.wait()
            if interrupted:
                # The shell has exited, so return cancellation promptly. The
                # finally block closes only our descriptor, without LOCK_UN:
                # any wedged descendant keeps the shared locks until it exits.
                return 128 + interrupted
            return result if result >= 0 else 128 - result
        finally:
            for item, handler in previous.items():
                signal.signal(item, handler)
    finally:
        if commands is not None:
            (commands / "sudo").unlink(missing_ok=True)
            commands.rmdir()


def supervise(args):
    require_root()
    if not BDF.fullmatch(args.bdf):
        raise Refusal("invalid reload BDF")
    os.umask(0o077)
    lifecycle_dfd, lifecycle_fd = acquire_lifecycle_lock()
    dfd = fd = legacy_dfd = legacy_fd = None
    try:
        dfd, fd = acquire_named_lock(STATE_DIR, "reload", "another reload transaction is still running")
        # Match the full-provisioning helper's lock order. An older journal
        # cannot be replayed by this supervisor, even if no worker owns its lock.
        legacy_dfd, legacy_fd = acquire_named_lock(
            LEGACY_DIR, "legacy reload", "another legacy reload transaction is still running")
        try:
            os.stat("journal.json", dir_fd=legacy_dfd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise Refusal("legacy recovery journal exists; complete legacy recovery before reload")
        env = supervised_environment()
        env[LOCK_ENV] = str(fd)
        env[LEGACY_LOCK_ENV] = str(legacy_fd)
        env[LIFECYCLE_LOCK_ENV] = str(lifecycle_fd)
        env["NV_RS_DEV_RELOAD_BDF"] = args.bdf
        if args.cuda_libdir:
            env["NV_RS_CUDA_LIBDIR"] = args.cuda_libdir
        else:
            env.pop("NV_RS_CUDA_LIBDIR", None)
        arguments = args.arguments
        if arguments[:1] == ["--"]:
            arguments = arguments[1:]
        script = Path(__file__).resolve().with_name("dev_reload.sh")
        return run_supervised_command(["sh", str(script), "--nv-rs-caps-locked", *arguments],
                                      env, (lifecycle_fd, fd, legacy_fd), script.parent.parent)
    finally:
        if legacy_fd is not None:
            os.close(legacy_fd)
        if legacy_dfd is not None:
            os.close(legacy_dfd)
        if fd is not None:
            os.close(fd)
        if dfd is not None:
            os.close(dfd)
        os.close(lifecycle_fd)
        os.close(lifecycle_dfd)


def supervise_lifecycle(args):
    require_root()
    settings = {}
    if len(args.settings) % 3:
        raise Refusal("lifecycle settings require --set NAME VALUE triples")
    for index in range(0, len(args.settings), 3):
        option, name, value = args.settings[index:index + 3]
        if option != "--set" or name not in LIFECYCLE_SETTINGS[args.kind] or name in settings or "\0" in value:
            raise Refusal("unsupported or duplicate lifecycle setting")
        settings[name] = value
    script = Path(__file__).resolve().parent.parent / (args.kind + ".sh")
    if not script.is_file():
        raise Refusal("lifecycle script is missing from the companion's repository")
    os.umask(0o077)
    dfd, fd = acquire_lifecycle_lock()
    try:
        env = supervised_environment()
        env.update(settings)
        env[LIFECYCLE_LOCK_ENV] = str(fd)
        return run_supervised_command(["bash", str(script), "--nv-rs-lifecycle-locked"],
                                      env, (fd,), script.parent, umask=0o022)
    finally:
        # Background workers share this OFD. Closing only our descriptor keeps
        # install/uninstall/reload excluded until the last such worker exits.
        os.close(fd)
        os.close(dfd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run")
    run.add_argument("bdf")
    run.add_argument("cuda_libdir")
    run.add_argument("arguments", nargs=argparse.REMAINDER)
    lifecycle = sub.add_parser("lifecycle")
    lifecycle.add_argument("kind", choices=tuple(LIFECYCLE_SETTINGS))
    lifecycle.add_argument("settings", nargs=argparse.REMAINDER)
    sub.add_parser("check-lock")
    sub.add_parser("check-lifecycle-lock")
    sub.add_parser("check-service")
    sub.add_parser("persistence")
    load = sub.add_parser("load")
    load.add_argument("bdf")
    load.add_argument("--check-directory", action="store_true")
    for action in ("plan", "unbind-caps", "clear"):
        sub.add_parser(action).add_argument("bdf")
    record = sub.add_parser("record")
    for name in ("bdf", "persisted", "aliases", "modeset_loaded", "modeset_args", "drm_loaded", "drm_args"):
        record.add_argument(name)
    record.add_argument("uvm_sysfs_compat", choices=("0", "1", "unknown"))
    args = parser.parse_args()
    try:
        if args.action == "run":
            return supervise(args)
        if args.action == "lifecycle":
            return supervise_lifecycle(args)
        if args.action == "check-lifecycle-lock":
            inherited_lifecycle_lock()
            return 0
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
                            args.modeset_args, args.drm_loaded, args.drm_args, args.uvm_sysfs_compat)
        elif args.action == "check-service":
            check_managed_service()
        elif args.action == "persistence":
            print(int(persistence_state()))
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
