#!/usr/bin/env python3
"""Root supervisor and data-only recovery journal for dev_reload.sh."""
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
STATE_DIR = Path("/run/nvidia-rs-dev-reload")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
DEV_DIR = Path("/dev/")
MODULE_DIR = Path("/sys/module")
PCI_DEVICES = Path("/sys/bus/pci/devices")
SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
LOCK_ENV = "NV_RS_DEV_RELOAD_LOCK_FD"
LIFECYCLE_DIR = Path("/run/nvdriver-lifecycle")
LIFECYCLE_LOCK_ENV = "NV_RS_LIFECYCLE_LOCK_FD"
LIFECYCLE_SETTINGS = {
    "install": frozenset(("KREL", "STANDALONE_DESKTOP", "LOAD_DESKTOP_KMS", "BUILD_BRIDGES",
                          "BIND_DEV_NODES", "CONFIGURE_MODPROBE", "CONFIGURE_UDEV", "UNLOAD_STOCK",
                          "EXTRACT_FIRMWARE", "MODPROBE_ARGS")),
    "uninstall": frozenset(("UNLOAD", "REMOVE_FIRMWARE")),
}
MAX_BYTES = 16384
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
CAP_RECEIPT = re.compile(
    r"(1|2|4323):([0-7]{4}):(0|[1-9][0-9]{0,9}):(0|[1-9][0-9]{0,9}):"
    r"(0|[1-9][0-9]{0,19}):([1-9][0-9]{0,19})"
)
PARAMETERS = {
    "modeset": {"virtual_display": 1, "modeset_sysfs_compat": 1, "max_alloc_mb": (1 << 64) - 1},
    "drm": {"modeset": 1, "fbdev": 1, "compat_drm_name": 1},
}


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

def inherited_lifecycle_lock():
    require_root()
    value = os.environ.get(LIFECYCLE_LOCK_ENV, "")
    if not re.fullmatch(r"[0-9]{1,9}", value) or int(value) < 3:
        raise Refusal("missing inherited lifecycle lock")
    fd = int(value)
    current = os.fstat(fd)
    check_stat(current, stat.S_ISREG, 0o600)
    dfd = secure_directory(LIFECYCLE_DIR)
    try:
        expected = os.stat("lock", dir_fd=dfd, follow_symlinks=False)
        check_stat(expected, stat.S_ISREG, 0o600)
        if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
            raise Refusal("inherited descriptor is not the lifecycle lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(dfd)
    return fd

def acquire_lifecycle_lock():
    # Install/uninstall/reload all acquire this first. Device-node helpers keep
    # their separate locks, so supervised systemd children cannot deadlock here.
    dfd = secure_directory(LIFECYCLE_DIR, create=True)
    fd = None
    try:
        fd = os.open("lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=dfd)
        check_stat(os.fstat(fd), stat.S_ISREG, 0o600)
        expected = os.stat("lock", dir_fd=dfd, follow_symlinks=False)
        check_stat(expected, stat.S_ISREG, 0o600)
        current = os.fstat(fd)
        if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
            raise Refusal("lifecycle lock changed while opening it")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refusal("another lifecycle or reload transaction is still running")
        return dfd, fd
    except BaseException:
        if fd is not None:
            os.close(fd)
        os.close(dfd)
        raise


def inherited_lock():
    require_root()
    inherited_lifecycle_lock()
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
    lifecycle_fd = inherited_lifecycle_lock()
    fd = inherited_lock()
    result = subprocess.run(argv, pass_fds=(lifecycle_fd, fd), text=True,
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
    if type(data) is not dict or type(data.get("schema")) is not int or data["schema"] not in (1, 2):
        raise Refusal("unsupported recovery journal schema")
    expected = ("schema", "bdf", "boot_id", "kernel_release", "modules", "aliases", "persistence_active")
    if data["schema"] == 2:
        expected += ("capabilities",)
        # Earlier snapshots predate the core UVM parameter.
        if "uvm_sysfs_compat" in data:
            boolean(data["uvm_sysfs_compat"])
            expected += ("uvm_sysfs_compat",)
    keys(data, expected)
    if type(data["bdf"]) is not str or not BDF.fullmatch(data["bdf"]):
        raise Refusal("invalid saved recovery BDF")
    if (data["bdf"], data["boot_id"], data["kernel_release"]) != identity(data["bdf"] if bdf is None else bdf):
        raise Refusal("recovery journal belongs to a different BDF, boot or kernel")
    boolean(data["persistence_active"])
    keys(data["modules"], PARAMETERS)
    for name, allowed in PARAMETERS.items():
        item = data["modules"][name]
        keys(item, ("loaded", "parameters"))
        boolean(item["loaded"])
        values = item["parameters"]
        if type(values) is not dict or not set(values) <= set(allowed):
            raise Refusal("unknown recovery module parameter")
        if not item["loaded"] and values:
            raise Refusal("absent module cannot have saved parameters")
        for parameter, value in values.items():
            if type(value) is not int or not 0 <= value <= allowed[parameter]:
                raise Refusal("invalid recovery module parameter value")
    aliases = data["aliases"]
    if type(aliases) is not list or len(aliases) > 256:
        raise Refusal("invalid recovery alias list")
    if any(type(name) is not str or not ALIAS.fullmatch(name) for name in aliases):
        raise Refusal("invalid recovery alias name")
    if aliases != sorted(set(aliases)):
        raise Refusal("recovery alias list is not canonical")
    if data["schema"] == 2:
        keys(data["capabilities"], ("receipts", "cleanup_pending"))
        boolean(data["capabilities"]["cleanup_pending"])
        validate_receipts(data["capabilities"]["receipts"])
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


def module_data(name, loaded, parameters):
    if loaded not in ("0", "1"):
        raise Refusal("invalid module snapshot flag")
    values = {}
    for item in parameters.split():
        pair = item.split("=")
        if len(pair) != 2 or pair[0] in values or pair[0] not in PARAMETERS[name]:
            raise Refusal("invalid module snapshot parameter")
        if not re.fullmatch(r"0|[1-9][0-9]{0,19}", pair[1]):
            raise Refusal("invalid module snapshot number")
        values[pair[0]] = int(pair[1])
    return {"loaded": loaded == "1", "parameters": values}


def mounted_aliases():
    names = {"nvidiactl", "nvidia-uvm", "nvidia-modeset"}
    names.update(path.name for path in DEV_DIR.glob("nvidia[0-9]*") if ALIAS.fullmatch(path.name))
    result = []
    for name in sorted(names):
        path = DEV_DIR / name
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        rc = command(["mountpoint", "--nofollow", "-q", "--", str(path)], capture=True, check=False).returncode
        if rc == 0:
            result.append(name)
        elif rc != 32:
            raise Refusal("cannot inspect standard device aliases")
    return result


def create_plan(args):
    if read_plan(args.bdf) is not None:
        raise Refusal("refusing to overwrite an existing recovery journal")
    bdf, boot, kernel = identity(args.bdf)
    if args.persisted not in ("0", "1"):
        raise Refusal("invalid persistence-service snapshot")
    data = {
        "schema": 2, "bdf": bdf, "boot_id": boot, "kernel_release": kernel,
        "modules": {
            "modeset": module_data("modeset", args.modeset, args.modeset_args),
            "drm": module_data("drm", args.drm, args.drm_args),
        },
        "aliases": sorted(args.aliases.split()),
        "persistence_active": args.persisted == "1",
        "capabilities": {"receipts": [], "cleanup_pending": False},
    }
    uvm = getattr(args, "uvm_sysfs_compat", "")
    if uvm not in ("", "0", "1"):
        raise Refusal("invalid UVM compatibility snapshot")
    if uvm:
        data["uvm_sysfs_compat"] = uvm == "1"
    check_managed_service()
    write_plan(data, args.bdf)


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


def capability_pending(data):
    if data["schema"] != 2:
        raise Refusal("legacy recovery journal has no capability permissions; automatic recovery cannot infer them")
    return data["capabilities"]["cleanup_pending"]


def capability_receipts(data):
    if capability_pending(data):
        raise Refusal("capability cleanup was interrupted before its receipts were confirmed; keeping the recovery journal")
    return data["capabilities"]["receipts"]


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
    data["capabilities"]["cleanup_pending"] = True
    write_plan(data, bdf)
    arguments = ["bash", "tools/bind_dev_nodes.sh", "--unbind-caps"]
    if saved:
        # The helper must check this after pinning its directory. A successful
        # lstat above cannot authorize a replacement created before that pin.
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
    data["capabilities"]["receipts"] = receipts
    if result.returncode < 0 or result.returncode >= 128:
        write_plan(data, bdf)
        raise Refusal("capability cleanup terminated without confirming complete receipts")
    # A normal helper failure still reports every completed deletion. Persist
    # that partial set before allowing the shell to attempt safe rollback.
    data["capabilities"]["cleanup_pending"] = False
    write_plan(data, bdf)
    return result.returncode


def print_plan(data):
    for name in ("modeset", "drm"):
        item = data["modules"][name]
        print(int(item["loaded"]))
        print(" ".join(f"{key}={value}" for key, value in sorted(item["parameters"].items())))
    print(" ".join(data["aliases"]))
    print(int(data["uvm_sysfs_compat"]) if "uvm_sysfs_compat" in data else "")
    print(int(data["persistence_active"]))


def restore_aliases(bdf):
    data = read_plan(bdf, required=True)
    wanted = set(data["aliases"])
    if not wanted:
        return
    present = set(mounted_aliases())
    if not present <= wanted:
        raise Refusal("unexpected mounted aliases appeared during recovery")
    failed = []
    # Restore independently: one unavailable source must not strand healthy
    # aliases after teardown. Every helper success still verifies its target.
    for alias in sorted(wanted):
        result = command(["bash", "tools/bind_dev_nodes.sh", "--bind", "--only", alias], check=False)
        if result.returncode:
            failed.append(alias)
    # Native major-195 character nodes are valid without a bind mount.
    if not set(mounted_aliases()) <= wanted:
        raise Refusal("unexpected mounted aliases appeared during recovery")
    if failed:
        raise Refusal("device aliases could not be restored: " + ", ".join(failed))


def verify_restored(bdf):
    data = read_plan(bdf, required=True)
    capability_receipts(data)
    for name, saved in data["modules"].items():
        path = MODULE_DIR / ("nvidia_rs_" + name)
        if path.is_dir() != saved["loaded"]:
            raise Refusal("display module restoration is incomplete")
        for parameter, expected in saved["parameters"].items():
            value = (path / "parameters" / parameter).read_text().strip()
            if parameter == "max_alloc_mb":
                if not re.fullmatch(r"0|[1-9][0-9]{0,19}", value):
                    raise Refusal("invalid restored module parameter")
                value = int(value)
            elif value in ("Y", "y", "1"):
                value = 1
            elif value in ("N", "n", "0"):
                value = 0
            else:
                raise Refusal("invalid restored module parameter")
            if value != expected:
                raise Refusal("display module parameters were not restored")
    if mounted_aliases() != data["aliases"]:
        raise Refusal("device alias restoration is incomplete")
    load = command(["systemctl", "show", "-p", "LoadState", "--value",
                    "nvidia-persistenced"], capture=True).stdout.strip()
    if load == "not-found":
        active = False
    elif load in ("loaded", "masked"):
        activity = command(["systemctl", "show", "-p", "ActiveState", "--value",
                            "nvidia-persistenced"], capture=True).stdout.strip()
        if activity not in ("active", "inactive", "failed"):
            raise Refusal("persistence service restoration is not stable")
        active = activity == "active"
    else:
        raise Refusal("cannot verify restored persistence service")
    if active != data["persistence_active"]:
        raise Refusal("persistence service state was not restored")


def abandon_missing():
    require_root()
    os.umask(0o077)
    lifecycle_dfd, lifecycle_fd = acquire_lifecycle_lock()
    dfd = None
    fd = None
    previous = {name: os.environ.get(name) for name in (LIFECYCLE_LOCK_ENV, LOCK_ENV)}
    try:
        dfd = directory()
        fd = os.open("lock", os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
        check_stat(os.fstat(fd), stat.S_ISREG, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refusal("another reload transaction is still running")
        os.environ[LIFECYCLE_LOCK_ENV] = str(lifecycle_fd)
        os.environ[LOCK_ENV] = str(fd)
        data = read_plan(None, required=True)
        try:
            (PCI_DEVICES / data["bdf"]).lstat()
        except FileNotFoundError:
            clear_plan(data["bdf"])
            print("Discarded recovery plan for missing PCI device " + data["bdf"] + ".")
        else:
            raise Refusal("saved PCI device still exists; resume its recovery plan")
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        if fd is not None:
            os.close(fd)
        if dfd is not None:
            os.close(dfd)
        os.close(lifecycle_fd)
        os.close(lifecycle_dfd)


def clear_plan(bdf):
    read_plan(bdf, required=True)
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
        # shim preserves both locks in already-root descendants. Lifecycle-only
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
    dfd = None
    fd = None
    try:
        dfd = directory(create=True)
        fd = os.open("lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=dfd)
        check_stat(os.fstat(fd), stat.S_ISREG, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refusal("another reload transaction is still running")
        env = supervised_environment()
        env[LOCK_ENV] = str(fd)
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
        return run_supervised_command(["sh", str(script), "--nv-rs-locked", *arguments],
                                      env, (lifecycle_fd, fd), script.parent.parent)
    finally:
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
    sub.add_parser("aliases")
    sub.add_parser("abandon-missing", help="discard a validated plan only when its saved PCI device is absent")
    for action in ("load", "clear", "restore-aliases", "verify-restored", "caps-pending"):
        sub.add_parser(action).add_argument("bdf")
    caps = sub.add_parser("caps")
    caps.add_argument("bdf")
    caps.add_argument("--check-directory", action="store_true")
    sub.add_parser("unbind-caps").add_argument("bdf")
    create = sub.add_parser("create")
    for name in ("bdf", "modeset", "modeset_args", "drm", "drm_args", "aliases", "persisted"):
        create.add_argument(name)
    create.add_argument("uvm_sysfs_compat", nargs="?", default="")
    args = parser.parse_args()
    try:
        if args.action == "run":
            return supervise(args)
        if args.action == "lifecycle":
            return supervise_lifecycle(args)
        if args.action == "check-lifecycle-lock":
            inherited_lifecycle_lock()
            return 0
        if args.action == "abandon-missing":
            abandon_missing()
            return 0
        inherited_lock()
        if args.action == "check-lock":
            return 0
        if args.action == "check-service":
            check_managed_service()
            return 0
        if args.action == "aliases":
            print(" ".join(mounted_aliases()))
        elif args.action == "load":
            data = read_plan(args.bdf)
            if data is not None:
                print_plan(data)
        elif args.action == "create":
            create_plan(args)
        elif args.action == "caps":
            receipts = capability_receipts(read_plan(args.bdf, required=True))
            if args.check_directory:
                check_capability_directory(receipts)
            print(" ".join(receipts))
        elif args.action == "caps-pending":
            print(int(capability_pending(read_plan(args.bdf, required=True))))
        elif args.action == "unbind-caps":
            return unbind_capabilities(args.bdf)
        elif args.action == "clear":
            clear_plan(args.bdf)
        elif args.action == "restore-aliases":
            restore_aliases(args.bdf)
        elif args.action == "verify-restored":
            verify_restored(args.bdf)
        return 0
    except (Refusal, OSError, ValueError, UnicodeError, RecursionError) as error:
        print(f"reload recovery refused: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
