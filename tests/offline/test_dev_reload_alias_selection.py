#!/usr/bin/env python3
"""Exercise dev_reload.sh alias recovery without modules or device access.

The production shell script runs with its /sys, /proc and /dev paths relocated
into a temporary fixture. Commands that can change host state are replaced by
fixture executables. The real companion holds real lifecycle/recovery flocks
and writes real journal files; only UID and filesystem/PATH roots are relocated.
Set NV_RELOAD_ALIAS_SCRIPT to test another script revision.
"""

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, contextmanager
from unittest import mock


SOURCE = Path(os.environ.get(
    "NV_RELOAD_ALIAS_SCRIPT",
    str(Path(__file__).resolve().parents[2] / "tools" / "dev_reload.sh"),
))
INSTALL_SOURCE = Path(os.environ.get(
    "NV_RELOAD_INSTALL_SCRIPT", str(Path(__file__).resolve().parents[2] / "install.sh"),
))
BDF = "0000:01:00.0"
ALIASES = ("nvidiactl", "nvidia0", "nvidia1", "nvidia-uvm", "nvidia-modeset")

COMMAND_STUB = r'''
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

root = Path(os.environ["NV_ALIAS_TEST_ROOT"])
config = json.loads((root / "config.json").read_text())
name = Path(sys.argv[0]).name
args = sys.argv[1:]
if name == "command_stub.py":
    name, args = args[0], args[1:]

def record(kind, values):
    line = json.dumps({"command": kind, "args": values}) + "\n"
    fd = os.open(root / "commands.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode())
    finally:
        os.close(fd)

def mounted():
    return set(json.loads((root / "mounted.json").read_text()))

def save_mounted(names):
    (root / "mounted.json").write_text(json.dumps(sorted(names)))

def save_generation(alias, generation=None):
    state = root / "mounted-generations.json"
    values = json.loads(state.read_text()) if state.exists() else {}
    if generation is None:
        values.pop(alias, None)
    else:
        values[alias] = generation
    state.write_text(json.dumps(values))

def capability_owner(minor, target):
    # Model a non-default device owner without requiring chown or privileges.
    state = root / "caps-owners.json"
    owners = json.loads(state.read_text()) if state.exists() else {}
    metadata = target.stat()
    return owners.get(str(minor), [metadata.st_uid, metadata.st_gid])

def save_capability_owner(minor, owner=None):
    state = root / "caps-owners.json"
    owners = json.loads(state.read_text()) if state.exists() else {}
    if owner is None:
        owners.pop(str(minor), None)
    else:
        owners[str(minor)] = owner
    state.write_text(json.dumps(owners))

def verify_inherited_locks():
    for variable, directory in (
            ("NV_RS_LIFECYCLE_LOCK_FD", "nvdriver-lifecycle"),
            ("NV_RS_DEV_RELOAD_CAPS_LOCK_FD", "nvdriver-dev-reload-caps"),
            ("NV_RS_DEV_RELOAD_LOCK_FD", "nvidia-rs-dev-reload")):
        value = os.environ.get(variable)
        if value is None:
            raise SystemExit("fixture command lost inherited " + variable)
        expected = root / "run" / directory / "lock"
        inherited = os.fstat(int(value))
        named = expected.stat()
        if (inherited.st_dev, inherited.st_ino) != (named.st_dev, named.st_ino):
            raise SystemExit("fixture command inherited a different lock")
        with expected.open("r+") as competing:
            try:
                fcntl.flock(competing.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise SystemExit("fixture command lost the transaction's flock")

if name == "sudo":
    with (root / "sudo-auth.jsonl").open("a") as authentication:
        authentication.write(json.dumps(args) + "\n")
    while args and args[0] in ("-n", "--"):
        args.pop(0)
    keep = tuple(int(os.environ[name]) for name in (
        "NV_RS_LIFECYCLE_LOCK_FD", "NV_RS_DEV_RELOAD_CAPS_LOCK_FD",
        "NV_RS_DEV_RELOAD_LOCK_FD") if name in os.environ)
    sys.exit(subprocess.run(args, check=False, pass_fds=keep).returncode)
elif name == "python3":
    if not args or Path(args[0]).resolve() != root / "tools/dev_reload_caps.py":
        raise SystemExit("unexpected state-helper invocation")
    spec = importlib.util.spec_from_file_location("reload_caps_fixture", args[0])
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    helper.OWNER_UID = os.geteuid()
    helper.STATE_DIR = root / "run/nvdriver-dev-reload-caps"
    helper.LEGACY_DIR = root / "run/nvidia-rs-dev-reload"
    helper.LIFECYCLE_DIR = root / "run/nvdriver-lifecycle"
    helper.BOOT_ID = root / "proc/sys/kernel/random/boot_id"
    helper.DEV_DIR = root / "dev"
    helper.SYSTEM_PATH = os.environ["PATH"]
    helper.INSTALLED_HELPER = root / "usr/local/sbin/nvdriver-bind-dev-nodes"
    helper.MANAGED_UNIT = root / "etc/systemd/system/nvdriver-devnodes.service"
    helper.UNIT_SEARCH_DIRS = tuple(root / path for path in (
        "etc/systemd/system", "run/systemd/system", "usr/lib/systemd/system", "lib/systemd/system"))
    if args[1:2] in (["run"], ["lifecycle"]):
        (root / "supervisor-process").write_text(str(os.getpid()))
    if args[1:] in (["check-lock"], ["check-lifecycle-lock"]):
        (root / "body-process-group").write_text(str(os.getpgrp()))
    if config.get("kill_state_after_caps_helper") and args[1:2] == ["unbind-caps"]:
        real_command = helper.command
        def kill_after_completed_cleanup(argv, **options):
            result = real_command(argv, **options)
            if argv[:3] == ["bash", "tools/bind_dev_nodes.sh", "--unbind-caps"]:
                (root / "state-killed-after-helper").write_text(str(result.returncode))
                # The helper has exited. Kill only the state process before it
                # can persist the successful receipt handoff.
                os.kill(os.getpid(), signal.SIGKILL)
            return result
        helper.command = kill_after_completed_cleanup
    sys.argv = [args[0], *args[1:]]
    sys.exit(helper.main())
elif name == "uname" and args == ["-r"]:
    verify_inherited_locks()
    print("fixture-kernel")
    sys.exit(0)
elif name == "sleep":
    time.sleep(0 if config.get("fast_poll") else 0.02)
    sys.exit(0)

verify_inherited_locks()
if name in ("rmmod", "insmod") or (name == "systemctl" and args[0] in ("stop", "start")) or (
        name == "alias-helper" and args[0] in ("--unbind", "--unbind-caps")):
    saved = json.loads((root / "run/nvdriver-dev-reload-caps/journal.json").read_text())
    if saved.get("schema") != 2 or "original" not in saved:
        raise SystemExit("host mutation before durable original recovery snapshot")
record(name, args)
if name == "mountpoint":
    alias = Path(args[-1]).name
    if alias == config.get("mountpoint_failure"):
        sys.exit(1)
    sys.exit(0 if alias in mounted() else 32)
elif name == "systemctl":
    service = root / "service-active"
    if args[0] == "show":
        if args[-1] == "nvidia-persistenced.service":
            if config.get("persistence_query_failure") or (
                    config.get("service_query_failure_after_stop") and (root / "service-stop-count").exists()):
                sys.exit(1)
            print("LoadState=" + config.get("persistence_load_state", "loaded"))
            print("ActiveState=" + config.get("persistence_active_state", "active" if service.exists() else "inactive"))
            sys.exit(0)
        if config.get("devnodes_query_failure"):
            sys.exit(4)
        properties = {
            "LoadState": "not-found", "ActiveState": "inactive", "SubState": "dead",
            "MainPID": "0", "ControlPID": "0", "Job": "0", "FragmentPath": "",
            "DropInPaths": "", "NeedDaemonReload": "no", "Type": "", "RemainAfterExit": "no",
        }
        properties.update(config.get("devnodes_properties", {}))
        for key, value in properties.items():
            if key != config.get("devnodes_missing_property"):
                print(f"{key}={value}")
        if config.get("devnodes_duplicate_property"):
            print("MainPID=0")
        sys.exit(0)
    if args[0] == "is-active":
        if config.get("service_query_failure_after_stop") and (root / "service-stop-count").exists():
            sys.exit(1)
        sys.exit(0 if service.exists() else 3)
    if args[0] == "stop":
        counter = root / "service-stop-count"
        count = int(counter.read_text()) + 1 if counter.exists() else 1
        counter.write_text(str(count))
        if count == config.get("load_display_on_stop_at"):
            (root / "sys/module" / config["late_display_module"]).mkdir(exist_ok=True)
        if count == config.get("service_stop_failure_at"):
            sys.exit(5)
        service.unlink(missing_ok=True)
    elif args[0] == "start":
        if not config.get("service_start_inactive"):
            service.touch()
elif name == "ls":
    if args[:1] == ["-l"] and Path(args[-1]).name == "fd":
        if config.get("holder_before_display") or (
                config.get("holder_after_display") and (root / "display-removed").exists()):
            print(f"fixture descriptor -> {root}/dev/nvidia0")
elif name == "alias-helper":
    mode = args[0]
    if mode in ("--unbind-caps", "--reconcile-caps", "--restore-caps"):
        receipts = []
        only_removed = mode == "--reconcile-caps" and args[1:2] == ["--only-removed"]
        expected_directory = None
        if mode in ("--restore-caps", "--reconcile-caps"):
            if mode == "--restore-caps" and len(args) < 2:
                sys.exit(2)
            for token in args[2:] if only_removed else args[1:]:
                parts = token.split(":")
                if (len(parts) != 6 or parts[0] not in {"1", "2", "4323"}
                        or re.fullmatch(r"[0-7]{4}", parts[1]) is None
                        or any(re.fullmatch(r"0|[1-9][0-9]*", part) is None for part in parts[2:])):
                    sys.exit(2)
                receipts.append(parts)
            if len({parts[0] for parts in receipts}) != len(receipts):
                sys.exit(2)
            if len({tuple(parts[4:]) for parts in receipts}) > 1:
                sys.exit(2)
        elif args != [mode]:
            if (len(args) != 3 or args[1] != "--expect-directory"
                    or re.fullmatch(r"(0|[1-9][0-9]*):[1-9][0-9]*", args[2]) is None):
                sys.exit(2)
            expected_directory = tuple(map(int, args[2].split(":")))
        registration = root / "caps-major"
        major = registration.read_text().strip() if registration.exists() else None
        caps = root / "dev/nvidia-caps"
        if mode == "--unbind-caps" and config.get("replace_caps_directory_before_unbind"):
            previous = root / "precheck-caps"
            caps.rename(previous)
            shutil.copytree(previous, caps)
            (root / "replacement-cap-identities.json").write_text(json.dumps({
                target.name: [target.stat().st_ino, target.stat().st_mode, target.read_text()]
                for target in caps.iterdir()
            }))
        if expected_directory is not None:
            directory = caps.stat()
            if caps.is_symlink() or (directory.st_dev, directory.st_ino) != expected_directory:
                sys.exit(7)
        if receipts:
            directory = caps.stat()
            if caps.is_symlink() or any(
                    (int(parts[4]), int(parts[5])) != (directory.st_dev, directory.st_ino)
                    for parts in receipts):
                sys.exit(7)
        if mode == "--unbind-caps":
            journal = json.loads((root / "run/nvdriver-dev-reload-caps/journal.json").read_text())
            if not journal["cleanup_pending"]:
                raise SystemExit("capability cleanup before durable pending fence")
            # Refuse any unproven canonical device before removing an owned one.
            for minor in (1, 2, 4323):
                target = caps / f"nvidia-cap{minor}"
                if not target.exists() and not target.is_symlink():
                    continue
                if (major is None or target.is_symlink() or not target.is_file()
                        or target.read_text() != f"{major}:{minor}\n"):
                    sys.exit(7)
            for minor in (1, 2, 4323):
                target = caps / f"nvidia-cap{minor}"
                if (major is not None and not target.is_symlink() and target.is_file()
                        and target.read_text() == f"{major}:{minor}\n"):
                    metadata = target.stat()
                    uid, gid = capability_owner(minor, target)
                    directory = target.parent.stat()
                    receipt = (f"{minor}:{metadata.st_mode & 0o7777:04o}:"
                               f"{uid}:{gid}:{directory.st_dev}:{directory.st_ino}")
                    target.unlink()
                    save_capability_owner(minor)
                    if minor == config.get("caps_unbind_interrupted_after"):
                        sys.exit(137)
                    if minor == config.get("caps_invalid_receipt_after"):
                        print(config.get("caps_invalid_receipt", "2:0400:$(touch pwned):0:1:1"), flush=True)
                        sys.exit(0)
                    print(receipt, flush=True)
                    if (config.get("caps_unbind_failure")
                            or minor == config.get("caps_unbind_failure_after")):
                        if config.get("replace_caps_directory"):
                            target.parent.rename(root / "previous-caps")
                            target.parent.mkdir()
                            (target.parent / "replacement-owner").write_text("untouched replacement\n")
                        sys.exit(7)
        elif mode == "--restore-caps":
            if major is None:
                sys.exit(7)
            failed = False
            for minor, mode_bits, uid, gid, _, _ in receipts:
                target = root / "dev/nvidia-caps" / f"nvidia-cap{minor}"
                expected = f"{major}:{minor}\n"
                allowed_mode = int(mode_bits, 8) & (0o444 if minor == "2" else 0o400)
                if target.exists() or target.is_symlink():
                    metadata = target.stat()
                    if (not target.is_file() or target.read_text() != expected
                            or metadata.st_mode & 0o7777 & ~allowed_mode
                            or capability_owner(minor, target) != [int(uid), int(gid)]):
                        failed = True
                else:
                    target.write_text(expected)
                    target.chmod(allowed_mode)
                    save_capability_owner(minor, [int(uid), int(gid)])
            sys.exit(7 if failed else 0)
        else:
            if only_removed and not receipts:
                sys.exit(0)
            if config.get("caps_reconcile_failure"):
                sys.exit(7)
            if receipts and major is None:
                sys.exit(7)
            if major is not None:
                receipt_map = {int(parts[0]): parts for parts in receipts}
                for minor in sorted(receipt_map) if only_removed else (1, 2, 4323):
                    target = root / "dev/nvidia-caps" / f"nvidia-cap{minor}"
                    expected = f"{major}:{minor}\n"
                    policy = 0o444 if minor == 2 else 0o400
                    receipt = receipt_map.get(minor)
                    allowed_mode = int(receipt[1], 8) & policy if receipt else policy
                    owner = [int(receipt[2]), int(receipt[3])] if receipt else [os.getuid(), os.getgid()]
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    target.write_text(expected)
                    target.chmod(allowed_mode)
                    save_capability_owner(minor, owner)
            (root / "caps-reconciled").touch()
        sys.exit(0)
    selected = args[2:] if len(args) > 1 and args[1] == "--only" else config["all_aliases"]
    if mode == "--bind":
        missing = set(config.get("missing_aliases", []))
        if not (root / "sys/module/nvidia_rs_modeset").exists():
            missing.add("nvidia-modeset")
        # Model the helper's strict all-requested-sources preflight. Reload must
        # invoke it separately for healthy aliases to recover after one fails.
        if config.get("selected_bind_failure") or missing.intersection(selected):
            sys.exit(8)
    current = mounted()
    for index, alias in enumerate(selected):
        target = root / "dev" / alias
        if mode == "--unbind":
            if alias in current:
                current.remove(alias)
                save_generation(alias)
                if not target.is_symlink() and target.is_file():
                    target.unlink()
            if config.get("partial_unbind_failure") and index == 0:
                save_mounted(current)
                sys.exit(1)
        elif mode == "--bind":
            if target.is_symlink():
                target.unlink()
            target.touch()
            current.add(alias)
            if alias == "nvidia-modeset":
                save_generation(alias, int((root / "modeset-generation").read_text()))
        else:
            sys.exit(2)
    save_mounted(current)
elif name == "rmmod":
    module = args[0]
    if not (root / "sys/module" / module).exists():
        sys.exit(1)
    delayed = config.get("delayed_rmmod") == module
    if delayed:
        if config.get("ignore_worker_term"):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        ready = root / "delayed-rmmod-ready"
        pending = ready.with_suffix(".tmp")
        pending.write_text(str(os.getpid()))
        pending.replace(ready)
        (root / "delayed-rmmod-service").write_text(
            "active" if (root / "service-active").exists() else "inactive")
        while not (root / "release-rmmod").exists():
            time.sleep(0.01)
    if config.get("rmmod_failure") == module:
        sys.exit(1)
    shutil.rmtree(root / "sys" / "module" / module, ignore_errors=True)
    if module == "nvidia_rs":
        (root / "caps-major").unlink(missing_ok=True)
    else:
        (root / "display-removed").touch()
    if delayed:
        (root / "delayed-rmmod-done").touch()
elif name == "insmod":
    module = Path(args[0]).name.removesuffix(".ko")
    if not Path(args[0]).is_file() or config.get("insmod_failure") == module:
        sys.exit(9)
    (root / "sys" / "module" / module).mkdir(parents=True, exist_ok=True)
    if module == "nvidia_rs":
        (root / "caps-major").write_text("241\n")
        if config.get("replace_caps_directory_on_load"):
            caps = root / "dev/nvidia-caps"
            caps.rename(root / "previous-caps")
            caps.mkdir()
            (caps / "replacement-owner").write_text("untouched replacement\n")
    elif module == "nvidia_rs_modeset":
        generation = root / "modeset-generation"
        generation.write_text(str(int(generation.read_text()) + 1))
elif name == "tee":
    target = Path(args[-1])
    data = sys.stdin.read()
    target.write_text(data)
    if target.name == "unbind":
        if config.get("delayed_pci_unbind"):
            if config.get("ignore_worker_term"):
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            ready = root / "delayed-unbind-ready"
            pending = ready.with_suffix(".tmp")
            pending.write_text(str(os.getpid()))
            pending.replace(ready)
            while not (root / "release-unbind").exists():
                time.sleep(0.01)
        if config.get("pci_unbind_failure"):
            sys.exit(6)
        if not config.get("pci_unbind_still_bound"):
            (target.parent / data.strip()).unlink(missing_ok=True)
        if config.get("delayed_pci_unbind"):
            (root / "delayed-unbind-done").touch()
    sys.stdout.write(data)
elif name == "udevadm":
    if config.get("udev_failure"):
        sys.exit(6)
elif name == "health":
    if args == ["post"] and config.get("post_health_failure"):
        sys.exit(1)
elif name == "journalctl":
    pass
else:
    raise SystemExit("unexpected fixture command: " + name)
'''


class ReloadAliasSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text()
        cls.shell = shutil.which("sh")
        if cls.shell is None or shutil.which("bash") is None:
            raise unittest.SkipTest("sh and bash are required")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="nvdriver-alias-reload-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for directory in ("bin", "tools", "kernel-open", "dev", "proc", "sys/module", "run"):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        boot = self.root / "proc/sys/kernel/random/boot_id"
        boot.parent.mkdir(parents=True)
        boot.write_text("00000000-1111-2222-3333-444444444444\n")
        (self.root / "proc/123/fd").mkdir(parents=True)
        (self.root / "proc/123/comm").write_text("fixture-client\n")
        (self.root / "sys/bus/pci/devices" / BDF).mkdir(parents=True)
        driver = self.root / "sys/bus/pci/drivers/nvidia_rs"
        driver.mkdir(parents=True)
        (driver / BDF).symlink_to(self.root / "sys/bus/pci/devices" / BDF)
        (self.root / "sys/module/nvidia_rs").mkdir()
        for name in ("nvidia_rs", "nvidia_rs_modeset", "nvidia_rs_drm"):
            (self.root / "kernel-open" / (name + ".ko")).write_text("fixture module\n")
        (self.root / "service-active").touch()
        (self.root / "sentinel").write_text("unrelated device alias target\n")
        for name in ALIASES:
            (self.root / "dev" / name).symlink_to(self.root / "sentinel")
        caps = self.root / "dev/nvidia-caps"
        caps.mkdir()
        (self.root / "caps-major").write_text("240\n")
        (self.root / "modeset-generation").write_text("0")
        for minor in (1, 2, 4323):
            (caps / f"nvidia-cap{minor}").write_text(f"240:{minor}\n")
        stub = self.root / "command_stub.py"
        stub.write_text("#!" + sys.executable + "\n" + COMMAND_STUB)
        stub.chmod(0o700)
        for name in ("sudo", "systemctl", "mountpoint", "rmmod", "insmod", "tee", "sleep", "udevadm", "journalctl", "ls", "python3", "uname"):
            (self.root / "bin" / name).symlink_to(stub)
        for name, command in (("bind_dev_nodes.sh", "alias-helper"), ("dev_health.sh", "health")):
            script = self.root / "tools" / name
            script.write_text('#!/bin/sh\nexec "$NV_ALIAS_TEST_PYTHON" "$NV_ALIAS_TEST_ROOT/command_stub.py" ' + command + ' "$@"\n')
            script.chmod(0o700)
        source = self.source
        for name in ("sys", "proc", "dev"):
            source = source.replace("/" + name + "/", str(self.root / name) + "/")
        self.script = self.root / "tools/dev_reload.sh"
        self.script.write_text(source)
        state_source = Path(os.environ.get("NV_RELOAD_CAPS_HELPER", SOURCE.with_name("dev_reload_caps.py")))
        shutil.copyfile(state_source, self.root / "tools/dev_reload_caps.py")
        self.journal = self.root / "run/nvdriver-dev-reload-caps/journal.json"
        self.config = {"all_aliases": list(ALIASES)}
        self.wanted = set()
        self.result = None

    def fixture(self, wanted, *, modules=(), **config):
        self.wanted = set(wanted)
        for name in self.wanted:
            path = self.root / "dev" / name
            path.unlink()
            path.touch()
        for module in modules:
            (self.root / "sys/module" / module).mkdir(parents=True, exist_ok=True)
        if "nvidia_rs_modeset" in modules:
            (self.root / "modeset-generation").write_text("1")
        generations = {"nvidia-modeset": 1} if "nvidia-modeset" in self.wanted else {}
        (self.root / "mounted-generations.json").write_text(json.dumps(generations))
        self.config.update(config)
        (self.root / "config.json").write_text(json.dumps(self.config))
        (self.root / "mounted.json").write_text(json.dumps(sorted(self.wanted)))

    def original_display_parameters(self):
        values = {
            "nvidia_rs_modeset": {"virtual_display": "Y", "max_alloc_mb": "256"},
            "nvidia_rs_drm": {"modeset": "Y", "fbdev": "N", "compat_drm_name": "Y"},
        }
        for module, parameters in values.items():
            directory = self.root / "sys/module" / module / "parameters"
            directory.mkdir(parents=True)
            for name, value in parameters.items():
                (directory / name).write_text(value + "\n")

    def assert_original_display_restored(self):
        self.assertIn(["kernel-open/nvidia_rs_modeset.ko", "virtual_display=1", "max_alloc_mb=256"], self.calls("insmod"))
        self.assertIn(["kernel-open/nvidia_rs_drm.ko", "modeset=1", "fbdev=0", "compat_drm_name=1"], self.calls("insmod"))
        self.assertTrue((self.root / "sys/module/nvidia_rs_modeset").exists())
        self.assertTrue((self.root / "sys/module/nvidia_rs_drm").exists())

    def environment(self):
        env = dict(os.environ)
        env.pop("BASH_ENV", None)
        env.pop("ENV", None)
        env.update({
            "PATH": str(self.root / "bin") + os.pathsep + env.get("PATH", "/usr/bin:/bin"),
            "NV_ALIAS_TEST_ROOT": str(self.root),
            "NV_ALIAS_TEST_PYTHON": sys.executable,
            "NV_RS_DEV_RELOAD_BDF": BDF,
        })
        return env

    def read_events(self):
        log = self.root / "commands.jsonl"
        self.events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def wait_for_worker_release(self, marker):
        # An orphan can remain a zombie after closing its descriptors. Wait for
        # completed fixture work AND an independently acquired lock, not PID
        # disappearance; a done marker alone can precede the final close.
        done = self.root / ("delayed-" + marker + "-done")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if done.exists():
                available = True
                for path in (self.journal.parent / "lock", self.root / "run/nvdriver-lifecycle/lock",
                             self.root / "run/nvidia-rs-dev-reload/lock"):
                    with path.open("r+") as lock:
                        try:
                            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            available = False
                if available:
                    return
            time.sleep(0.01)
        self.fail(f"fixture worker did not complete and release its lock ({marker})")

    def run_reload(self, *arguments):
        self.result = subprocess.run(
            [self.shell, str(self.script), *arguments], cwd=self.root, env=self.environment(),
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
        )
        self.read_events()
        return self.result

    def lifecycle_command(self, kind="install", *settings):
        return [str(self.root / "bin/python3"), str(self.root / "tools/dev_reload_caps.py"),
                "lifecycle", kind, *settings]

    def lifecycle_fixture(self, *, worker=False):
        probe = self.root / "lifecycle-probe.py"
        probe.write_text('''import fcntl, json, os, signal, sys, time
from pathlib import Path
root = Path(os.environ["NV_ALIAS_TEST_ROOT"])
fd = int(os.environ["NV_RS_LIFECYCLE_LOCK_FD"])
lock = root / "run/nvdriver-lifecycle/lock"
actual, expected = os.fstat(fd), lock.stat()
assert (actual.st_dev, actual.st_ino) == (expected.st_dev, expected.st_ino)
assert "NV_RS_DEV_RELOAD_CAPS_LOCK_FD" not in os.environ
with lock.open("r+") as other:
    try:
        fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    else:
        raise AssertionError("lifecycle worker lost its flock")
old_mask = os.umask(0)
os.umask(old_mask)
(root / "lifecycle-observed.json").write_text(json.dumps({"env": dict(os.environ), "umask": old_mask}))
(root / "lifecycle-config").write_text("fixture configuration\\n")
if "--worker" in sys.argv:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    ready = root / "lifecycle-worker-ready"
    pending = ready.with_suffix(".tmp")
    pending.write_text(str(os.getpid()))
    pending.replace(ready)
    while not (root / "release-lifecycle").exists():
        time.sleep(0.01)
    (root / "lifecycle-worker-done").touch()
''')
        body = ('#!/bin/bash\nset -eu\n'
                '[ "$#" -eq 1 ] && [ "$1" = --nv-rs-lifecycle-locked ] || exit 95\n'
                'python3 tools/dev_reload_caps.py check-lifecycle-lock\n')
        if worker:
            body += 'sudo -- "$NV_ALIAS_TEST_PYTHON" "$NV_ALIAS_TEST_ROOT/lifecycle-probe.py" --worker &\nwait "$!"\n'
        else:
            body += 'exec sudo -- "$NV_ALIAS_TEST_PYTHON" "$NV_ALIAS_TEST_ROOT/lifecycle-probe.py"\n'
        for kind in ("install", "uninstall"):
            (self.root / (kind + ".sh")).write_text(body)
        return body

    def calls(self, command):
        return [event["args"] for event in self.events if event["command"] == command]

    def retry_config(self, **changes):
        self.config.update(changes)
        (self.root / "config.json").write_text(json.dumps(self.config))
        (self.root / "commands.jsonl").unlink(missing_ok=True)

    def companion(self):
        spec = importlib.util.spec_from_file_location("reload_caps_direct_fixture", self.root / "tools/dev_reload_caps.py")
        state = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(state)
        state.OWNER_UID = os.geteuid()
        state.STATE_DIR = self.journal.parent
        state.LEGACY_DIR = self.root / "run/nvidia-rs-dev-reload"
        state.LIFECYCLE_DIR = self.root / "run/nvdriver-lifecycle"
        state.BOOT_ID = self.root / "proc/sys/kernel/random/boot_id"
        state.DEV_DIR = self.root / "dev"
        state.INSTALLED_HELPER = self.root / "usr/local/sbin/nvdriver-bind-dev-nodes"
        state.MANAGED_UNIT = self.root / "etc/systemd/system/nvdriver-devnodes.service"
        state.UNIT_SEARCH_DIRS = tuple(self.root / path for path in (
            "etc/systemd/system", "run/systemd/system", "usr/lib/systemd/system", "lib/systemd/system"))
        return state

    @contextmanager
    def fixture_locks(self, state, flags):
        # Register cleanup before flock or any later acquisition can fail.
        with ExitStack() as stack:
            lifecycle_fd = os.open(state.LIFECYCLE_DIR / "lock", os.O_RDWR | os.O_CREAT | flags, 0o600)
            stack.callback(os.close, lifecycle_fd)
            fcntl.flock(lifecycle_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fd = os.open(state.STATE_DIR / "lock", os.O_RDWR | os.O_CREAT | flags, 0o600)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            legacy_dfd, legacy_fd = state.acquire_named_lock(state.LEGACY_DIR, "legacy reload", "busy")
            stack.callback(os.close, legacy_dfd)
            stack.callback(os.close, legacy_fd)
            yield lifecycle_fd, fd, legacy_fd

    @contextmanager
    def locked_companion(self):
        state = self.companion()
        state.LIFECYCLE_DIR.mkdir(mode=0o700, exist_ok=True)
        state.STATE_DIR.mkdir(mode=0o700, exist_ok=True)
        with self.fixture_locks(state, os.O_NOFOLLOW) as (lifecycle_fd, fd, legacy_fd):
            with mock.patch.dict(os.environ, {state.LOCK_ENV: str(fd), state.LIFECYCLE_LOCK_ENV: str(lifecycle_fd),
                                              state.LEGACY_LOCK_ENV: str(legacy_fd)}):
                yield state

    def test_fixture_locks_release_on_legacy_setup_failure(self):
        state = self.companion()
        with mock.patch.object(self, "companion", return_value=state), \
                mock.patch.object(state, "acquire_named_lock", side_effect=OSError("legacy open failed")):
            with self.assertRaisesRegex(OSError, "legacy open failed"):
                with self.locked_companion():
                    self.fail("fixture setup should have refused")
        # Both earlier locks must be independently acquirable after failure.
        for directory in (state.LIFECYCLE_DIR, state.STATE_DIR):
            with (directory / "lock").open("r+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def install_managed_service(self, *, legacy=False):
        state = self.companion()
        state.MANAGED_UNIT.parent.mkdir(parents=True, exist_ok=True)
        state.MANAGED_UNIT.write_bytes(state.MANAGED_UNIT_BYTES)
        state.MANAGED_UNIT.chmod(0o644)
        state.INSTALLED_HELPER.parent.mkdir(parents=True, exist_ok=True)
        state.INSTALLED_HELPER.write_bytes(
            b"#!/bin/sh\necho legacy-helper-must-never-run >&2\nexit 99\n" if legacy
            else (self.root / "tools/bind_dev_nodes.sh").read_bytes())
        state.INSTALLED_HELPER.chmod(0o755)
        self.retry_config(devnodes_properties={
            "LoadState": "loaded", "ActiveState": "active", "SubState": "exited",
            "FragmentPath": str(state.MANAGED_UNIT), "Type": "oneshot", "RemainAfterExit": "yes",
        })
        return state

    def assert_snapshot_restored(self):
        current = set(json.loads((self.root / "mounted.json").read_text()))
        self.assertEqual(current, self.wanted, self.result)
        for alias in set(ALIASES) - self.wanted:
            path = self.root / "dev" / alias
            self.assertTrue(path.is_symlink(), (alias, self.result))
            self.assertEqual(path.readlink(), self.root / "sentinel")

    def assert_helper_selection(self, modes):
        calls = [call for call in self.calls("alias-helper") if call[0] in ("--bind", "--unbind")]
        index = 0
        for mode in modes:
            if mode == "--bind":
                batch = calls[index:index + len(self.wanted)]
                self.assertEqual(len(batch), len(self.wanted), calls)
                for call in batch:
                    self.assertEqual(call[:2], [mode, "--only"], call)
                    self.assertEqual(len(call), 3, call)
                self.assertEqual({call[2] for call in batch}, self.wanted, batch)
                index += len(self.wanted)
            else:
                self.assertLess(index, len(calls), calls)
                call = calls[index]
                self.assertEqual(call[:2], [mode, "--only"], call)
                self.assertEqual(set(call[2:]), self.wanted, call)
                self.assertEqual(len(call[2:]), len(self.wanted), call)
                index += 1
        self.assertEqual(index, len(calls), calls)

    def assert_caps(self, major):
        for minor in (1, 2, 4323):
            target = self.root / "dev/nvidia-caps" / f"nvidia-cap{minor}"
            if major is None:
                self.assertFalse(target.exists(), target)
            else:
                self.assertEqual(target.read_text(), f"{major}:{minor}\n")

    def caps_calls(self, mode):
        return [call for call in self.calls("alias-helper") if call[0] == mode]

    def assert_restore_receipts(self, minors, mode="--restore-caps"):
        calls = self.caps_calls(mode)
        self.assertEqual(len(calls), 1, calls)
        offset = 1
        if mode == "--reconcile-caps":
            self.assertEqual(calls[0][1], "--only-removed", calls)
            offset = 2
        receipts = [token.split(":") for token in calls[0][offset:]]
        self.assertTrue(all(len(parts) == 6 for parts in receipts), receipts)
        self.assertEqual([parts[0] for parts in receipts], minors)
        return receipts

    def restrict_capability(self):
        node = self.root / "dev/nvidia-caps/nvidia-cap2"
        node.chmod(0o400)
        # Virtual ownership lets this integration fixture distinguish receipt
        # restoration from default-owner creation without privileged chown.
        (self.root / "caps-owners.json").write_text(json.dumps({"2": [9123, 9124]}))
        directory = node.parent.stat()
        self.restricted_receipt = ["2", "0400", "9123", "9124",
                                   str(directory.st_dev), str(directory.st_ino)]

    def assert_restricted_capability(self, major):
        node = self.root / "dev/nvidia-caps/nvidia-cap2"
        self.assertEqual(node.read_text(), f"{major}:2\n")
        self.assertEqual(node.stat().st_mode & 0o7777, 0o400)
        self.assertEqual(json.loads((self.root / "caps-owners.json").read_text())["2"], [9123, 9124])
        receipts = self.assert_restore_receipts(["1", "2", "4323"], "--reconcile-caps")
        self.assertEqual(receipts[1], self.restricted_receipt)

    def assert_caps_removed_before_core_teardown(self):
        cleanups = [index for index, event in enumerate(self.events)
                    if event["command"] == "alias-helper" and event["args"][0] == "--unbind-caps"]
        self.assertEqual(len(cleanups), 1, self.events)
        cleanup = cleanups[0]
        teardown = [index for index, event in enumerate(self.events)
                    if event == {"command": "rmmod", "args": ["nvidia_rs"]}]
        self.assertTrue(teardown, self.events)
        self.assertLess(cleanup, min(teardown), self.events)

    def node_identity(self):
        paths = [self.root / "dev" / name for name in ALIASES]
        paths.extend(self.root / "dev/nvidia-caps" / f"nvidia-cap{minor}" for minor in (1, 2, 4323))
        return {
            str(path): None if not path.exists() and not path.is_symlink() else (
                path.lstat().st_ino, path.lstat().st_mode,
                str(path.readlink()) if path.is_symlink() else path.read_bytes(),
            ) for path in paths
        }

    def assert_no_teardown(self):
        self.assertFalse(self.calls("rmmod") + self.calls("insmod") + self.calls("tee") + self.calls("alias-helper"))
        self.assertFalse(any(call[0] in ("start", "stop") for call in self.calls("systemctl")))

    def test_managed_service_template_matches_installer(self):
        import re
        match = re.search(
            r"sudo tee /etc/systemd/system/nvdriver-devnodes\.service[^\n]*<<'EOF'\n(.*?)\nEOF",
            INSTALL_SOURCE.read_text(), re.S,
        )
        self.assertIsNotNone(match, "installer must expose the managed unit contract")
        self.assertEqual(self.companion().MANAGED_UNIT_BYTES, (match.group(1) + "\n").encode())

    def test_lifecycle_settings_preserve_arguments_and_sanitize_execution_environment(self):
        self.fixture(set())
        self.lifecycle_fixture()
        startup = self.root / "untrusted-startup.sh"
        startup.write_text('touch "$NV_ALIAS_TEST_ROOT/unsafe-startup-ran"\n')
        env = self.environment()
        env.update({"BASH_ENV": str(startup), "ENV": str(startup), "PYTHONPATH": str(self.root / "absent-python"),
                    "PYTHONINSPECT": "", "LD_PRELOAD": "", "LD_LIBRARY_PATH": "", "NODE_OPTIONS": "--invalid",
                    "BASH_FUNC_unused%%": "() { :; }", "UNLOAD": "ambient-value-must-not-pass",
                    "BIND_DEV_NODES": "ambient-value-must-not-pass"})
        arguments = "--parameter=two words literal=$() `data`"
        result = subprocess.run(self.lifecycle_command("install", "--set", "BIND_DEV_NODES", "0",
                                                       "--set", "MODPROBE_ARGS", arguments),
                                cwd=self.root, env=env, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result)
        observed = json.loads((self.root / "lifecycle-observed.json").read_text())
        self.assertEqual(observed["env"]["BIND_DEV_NODES"], "0")
        self.assertEqual(observed["env"]["MODPROBE_ARGS"], arguments)
        self.assertNotIn("UNLOAD", observed["env"])
        for key in ("BASH_ENV", "ENV", "PYTHONPATH", "PYTHONINSPECT", "LD_PRELOAD", "LD_LIBRARY_PATH",
                    "NODE_OPTIONS", "BASH_FUNC_unused%%"):
            self.assertNotIn(key, observed["env"])
        self.assertFalse((self.root / "unsafe-startup-ran").exists())
        self.assertEqual(observed["umask"], 0o022)
        self.assertEqual((self.root / "lifecycle-config").stat().st_mode & 0o777, 0o644)
        self.assertEqual((self.root / "run/nvdriver-lifecycle").stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.root / "run/nvdriver-lifecycle/lock").stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.journal.parent.exists(), "host supervisor must not take the node/recovery lock")

    def test_lifecycle_rejects_unknown_or_duplicate_settings_before_execution(self):
        self.fixture(set())
        self.lifecycle_fixture()
        for kind, settings in (
                ("install", ("--set", "PATH", "/unsafe")),
                ("install", ("--set", "BASH_ENV", "/unsafe")),
                ("install", ("--set", "UNLOAD", "0")),
                ("uninstall", ("--set", "UNLOAD", "0", "--set", "UNLOAD", "1")),
                ("uninstall", ("--set", "UNLOAD")), ("unknown-script", ())):
            with self.subTest(kind=kind, settings=settings):
                result = subprocess.run(self.lifecycle_command(kind, *settings), cwd=self.root,
                                        env=self.environment(), text=True, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 2, result)
                self.assertFalse((self.root / "lifecycle-config").exists())
                self.assertFalse((self.root / "run/nvdriver-lifecycle").exists())

    def test_lifecycle_marker_requires_the_valid_inherited_lock(self):
        self.fixture(set())
        self.lifecycle_fixture()
        result = subprocess.run(["bash", str(self.root / "install.sh"), "--nv-rs-lifecycle-locked"],
                                cwd=self.root, env=self.environment(), text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 2, result)
        self.assertIn("missing inherited lifecycle lock", result.stderr)
        self.assertFalse((self.root / "lifecycle-config").exists())
        with self.locked_companion() as state:
            unrelated = self.root / "unrelated-lock"
            unrelated.write_text("")
            unrelated.chmod(0o600)
            with unrelated.open("r+") as descriptor:
                with mock.patch.dict(os.environ, {state.LIFECYCLE_LOCK_ENV: str(descriptor.fileno())}):
                    with self.assertRaisesRegex(state.Refusal, "not the lifecycle lock"):
                        state.inherited_lifecycle_lock()

    def test_unsafe_lifecycle_lock_or_directory_refuses_before_journal(self):
        self.fixture(set())
        directory = self.root / "run/nvdriver-lifecycle"
        outside = self.root / "outside-lifecycle-lock"
        for kind in ("lock-mode", "lock-symlink", "lock-hardlink", "directory-mode"):
            with self.subTest(kind=kind):
                if directory.exists():
                    shutil.rmtree(directory)
                outside.unlink(missing_ok=True)
                directory.mkdir(mode=0o700)
                lock = directory / "lock"
                lock.write_text("")
                lock.chmod(0o600)
                if kind == "lock-mode":
                    lock.chmod(0o666)
                elif kind == "lock-symlink":
                    outside.write_text("")
                    outside.chmod(0o600)
                    lock.unlink()
                    lock.symlink_to(outside)
                elif kind == "lock-hardlink":
                    os.link(lock, outside)
                else:
                    directory.chmod(0o755)
                result = self.run_reload()
                self.assertEqual(result.returncode, 2, result)
                self.assertFalse(self.journal.parent.exists())
                self.assertEqual(self.events, [])

    def test_lifecycle_worker_excludes_reload_and_retains_lock_after_cancellation(self):
        self.fixture(set())
        self.lifecycle_fixture(worker=True)
        stdout, stderr = self.root / "lifecycle.stdout", self.root / "lifecycle.stderr"
        release = self.root / "release-lifecycle"
        with stdout.open("w") as output, stderr.open("w") as errors:
            process = subprocess.Popen(self.lifecycle_command(), cwd=self.root, env=self.environment(),
                                       stdout=output, stderr=errors, start_new_session=True)
            try:
                ready = self.root / "lifecycle-worker-ready"
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(ready.exists(), stdout.read_text() + stderr.read_text())
                worker = int(ready.read_text())
                self.assertFalse(self.journal.exists())
                refused = self.run_reload()
                self.assertEqual(refused.returncode, 2, refused)
                self.assertIn("lifecycle", refused.stderr)
                self.assertFalse(self.journal.parent.exists(), "global lock must precede journal acquisition")
                os.kill(process.pid, signal.SIGTERM)
                self.assertEqual(process.wait(timeout=3), 128 + signal.SIGTERM)
                os.kill(worker, 0)
                with (self.root / "run/nvdriver-lifecycle/lock").open("r+") as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                refused = subprocess.run(self.lifecycle_command("uninstall"), cwd=self.root,
                                         env=self.environment(), text=True, capture_output=True, timeout=5)
                self.assertEqual(refused.returncode, 2, refused)
                self.assertIn("lifecycle", refused.stderr)
                release.touch()
                deadline = time.monotonic() + 5
                released = False
                while time.monotonic() < deadline:
                    if (self.root / "lifecycle-worker-done").exists():
                        with (self.root / "run/nvdriver-lifecycle/lock").open("r+") as lock:
                            try:
                                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            except BlockingIOError:
                                pass
                            else:
                                released = True
                                break
                    time.sleep(0.01)
                self.assertTrue(released, "worker must finish and independently release its lock")
            finally:
                release.touch()
                group = self.root / "body-process-group"
                if group.exists():
                    try:
                        os.killpg(int(group.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=5)
        self.lifecycle_fixture()
        result = subprocess.run(self.lifecycle_command("uninstall", "--set", "UNLOAD", "0"), cwd=self.root,
                                env=self.environment(), text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(json.loads((self.root / "lifecycle-observed.json").read_text())["env"]["UNLOAD"], "0")

    def test_current_managed_service_allows_reload(self):
        self.fixture({"nvidiactl", "nvidia1"})
        self.install_managed_service()
        result = self.run_reload()
        self.assertEqual(result.returncode, 0, result)
        self.assert_snapshot_restored()
        self.assertFalse(self.journal.exists())

    def test_legacy_managed_service_refuses_before_new_snapshot(self):
        self.fixture({"nvidiactl", "nvidia1"})
        self.install_managed_service(legacy=True)
        original = self.node_identity()
        result = self.run_reload()
        self.assertEqual(result.returncode, 2, result)
        self.assertIn("installed device-node helper does not match", result.stderr)
        self.assertNotIn("legacy-helper-must-never-run", result.stderr)
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.node_identity(), original)
        self.assertTrue((self.root / "service-active").exists())
        self.assert_no_teardown()

    def test_masked_inactive_legacy_service_is_quiesced(self):
        self.fixture(set())
        self.install_managed_service(legacy=True)
        properties = dict(self.config["devnodes_properties"], LoadState="masked", ActiveState="inactive", SubState="dead")
        self.retry_config(devnodes_properties=properties)
        result = self.run_reload()
        self.assertEqual(result.returncode, 0, result)
        self.assertNotIn("legacy-helper-must-never-run", result.stderr)

    def test_unknown_or_running_managed_service_refuses_without_mutation(self):
        self.fixture({"nvidia1"})
        self.install_managed_service()
        valid = dict(self.config["devnodes_properties"])
        cases = (
            {"MainPID": "123"}, {"ControlPID": "124"}, {"Job": "125 start"},
            {"LoadState": "error"}, {"ActiveState": "activating", "SubState": "start"},
            {"ActiveState": "failed", "SubState": "failed"}, {"NeedDaemonReload": "yes"},
            {"Type": "simple"}, {"RemainAfterExit": "no"},
            {"FragmentPath": "/unrecognized/custom.service"}, {"DropInPaths": "/custom/override.conf"},
        )
        original = self.node_identity()
        for changed in cases:
            with self.subTest(changed=changed):
                self.retry_config(devnodes_properties={**valid, **changed})
                result = self.run_reload()
                self.assertEqual(result.returncode, 2, result)
                self.assertFalse(self.journal.exists())
                self.assertEqual(self.node_identity(), original)
                self.assert_no_teardown()
        for changed in ({"devnodes_query_failure": True}, {"devnodes_missing_property": "MainPID"},
                        {"devnodes_duplicate_property": True}):
            with self.subTest(changed=changed):
                self.retry_config(devnodes_properties=valid, devnodes_query_failure=False,
                                  devnodes_missing_property=None, devnodes_duplicate_property=False)
                self.retry_config(**changed)
                result = self.run_reload()
                self.assertEqual(result.returncode, 2, result)
                self.assertFalse(self.journal.exists())
                self.assert_no_teardown()

    def test_changed_or_unsafe_installed_files_refuse_before_new_snapshot(self):
        self.fixture(set())
        state = self.install_managed_service()
        valid_unit = state.MANAGED_UNIT.read_bytes()
        valid_helper = state.INSTALLED_HELPER.read_bytes()
        for kind in ("custom-unit", "writable-unit", "writable-helper", "linked-helper", "missing-helper"):
            with self.subTest(kind=kind):
                state.MANAGED_UNIT.write_bytes(valid_unit)
                state.MANAGED_UNIT.chmod(0o644)
                state.INSTALLED_HELPER.unlink(missing_ok=True)
                state.INSTALLED_HELPER.write_bytes(valid_helper)
                state.INSTALLED_HELPER.chmod(0o755)
                if kind == "custom-unit":
                    state.MANAGED_UNIT.write_bytes(valid_unit + b"\n# customized deployment\n")
                elif kind == "writable-unit":
                    state.MANAGED_UNIT.chmod(0o666)
                elif kind == "writable-helper":
                    state.INSTALLED_HELPER.chmod(0o777)
                else:
                    state.INSTALLED_HELPER.unlink()
                    if kind == "linked-helper":
                        state.INSTALLED_HELPER.symlink_to(self.root / "tools/bind_dev_nodes.sh")
                self.retry_config()
                result = self.run_reload()
                self.assertEqual(result.returncode, 2, result)
                self.assertFalse(self.journal.exists())
                self.assert_no_teardown()

    def test_absent_systemctl_requires_no_managed_deployment_markers(self):
        self.fixture(set())
        with self.locked_companion() as state, mock.patch.object(state.shutil, "which", return_value=None):
            state.check_managed_service()
            self.assertFalse(state.persistence_state())
            for marker in (state.INSTALLED_HELPER, state.MANAGED_UNIT,
                           state.UNIT_SEARCH_DIRS[1] / (state.MANAGED_UNIT.name + ".d")):
                with self.subTest(marker=marker):
                    marker.parent.mkdir(parents=True, exist_ok=True)
                    marker.touch()
                    with self.assertRaisesRegex(state.Refusal, "cannot inspect managed"):
                        state.check_managed_service()
                    marker.unlink()

    def test_destructive_retry_rechecks_installed_helper_but_pending_recovery_is_available(self):
        self.fixture({"nvidiactl", "nvidia1"}, post_health_failure=True)
        state = self.install_managed_service()
        self.assertNotEqual(self.run_reload().returncode, 0)
        saved = self.journal.read_bytes()
        state.INSTALLED_HELPER.write_text("#!/bin/sh\nexit 99\n")
        self.retry_config(post_health_failure=False)
        original = self.node_identity()
        result = self.run_reload()
        self.assertEqual(result.returncode, 2, result)
        self.assertIn("installed device-node helper does not match", result.stderr)
        self.assertEqual(self.journal.read_bytes(), saved)
        self.assertEqual(self.node_identity(), original)
        self.assert_no_teardown()
        # An already-pending original plan may still recover independent
        # resources without executing the old service helper or doing teardown.
        plan = json.loads(saved)
        plan["cleanup_pending"] = True
        self.journal.write_text(json.dumps(plan))
        pending = self.journal.read_bytes()
        (self.root / "sys/bus/pci/drivers/nvidia_rs" / BDF).symlink_to(self.root / "sys/bus/pci/devices" / BDF)
        (self.root / "service-active").unlink(missing_ok=True)
        self.retry_config()
        result = self.run_reload()
        self.assertEqual(result.returncode, 2, result)
        self.assert_snapshot_restored()
        self.assertTrue((self.root / "service-active").exists())
        self.assertFalse(self.calls("rmmod") + self.calls("tee"))
        self.assertFalse(any(call[0] == "show" and call[-1] == "nvdriver-devnodes.service"
                             for call in self.calls("systemctl")))
        self.assertFalse(any(call[0] != "--bind" for call in self.calls("alias-helper")))
        self.assertEqual(self.journal.read_bytes(), pending)

    def maximal_receipt_plan(self, *, reserve):
        maximum = "7777:4294967294:4294967294:18446744073709551615:18446744073709551615"
        receipts = [f"{minor}:{maximum}" for minor in (1, 2, 4323)]
        plan = {"schema": 2, "bdf": BDF, "boot_id": "00000000-1111-2222-3333-444444444444",
                "kernel_release": "fixture-kernel", "receipts": receipts if reserve else [],
                "cleanup_pending": False, "original": {
                    "aliases": [], "persistence_active": False,
                    "modeset": {"loaded": False, "parameters": {}},
                    "drm": {"loaded": False, "parameters": {}},
                }}
        aliases = plan["original"]["aliases"]
        while True:
            aliases.append(f"nvidia{1000000000 + len(aliases)}")
            if len((json.dumps(plan, sort_keys=True, indent=2) + "\n").encode()) > 8192:
                aliases.pop()
                break
        return plan, receipts

    def test_original_snapshot_reserves_all_receipts_before_acceptance(self):
        self.fixture(set())
        plan, _ = self.maximal_receipt_plan(reserve=False)
        with self.locked_companion() as state:
            def command(argv, **options):
                self.assertEqual(argv, ["uname", "-r"])
                return subprocess.CompletedProcess(argv, 0, "fixture-kernel\n", "")
            with mock.patch.object(state, "command", side_effect=command), mock.patch.object(state.shutil, "which", return_value=None):
                with self.assertRaisesRegex(state.Refusal, "insufficient space"):
                    state.record_original(BDF, "0", " ".join(plan["original"]["aliases"]), "0", "", "0", "")
        self.assertFalse(self.journal.exists())
        self.assert_caps(240)

    def test_older_full_snapshot_refuses_cleanup_before_pending_or_unlink(self):
        self.fixture(set())
        plan, _ = self.maximal_receipt_plan(reserve=False)
        with self.locked_companion() as state:
            def command(argv, **options):
                self.assertEqual(argv, ["uname", "-r"], "must not reach destructive helper")
                return subprocess.CompletedProcess(argv, 0, "fixture-kernel\n", "")
            with mock.patch.object(state, "command", side_effect=command):
                state.write_plan(plan, BDF)  # Simulate a valid older journal.
                saved = self.journal.read_bytes()
                with self.assertRaisesRegex(state.Refusal, "insufficient space"):
                    state.unbind_capabilities(BDF)
                self.assertEqual(self.journal.read_bytes(), saved)
        self.assert_caps(240)

    def test_largest_reserved_snapshot_can_commit_maximum_receipts(self):
        self.fixture(set())
        plan, receipts = self.maximal_receipt_plan(reserve=True)
        calls = []
        with self.locked_companion() as state:
            def command(argv, **options):
                if argv == ["uname", "-r"]:
                    return subprocess.CompletedProcess(argv, 0, "fixture-kernel\n", "")
                self.assertEqual(argv, ["bash", "tools/bind_dev_nodes.sh", "--unbind-caps"])
                self.assertTrue(json.loads(self.journal.read_text())["cleanup_pending"])
                calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, "\n".join(receipts) + "\n", "")
            with mock.patch.object(state, "command", side_effect=command), mock.patch.object(state.shutil, "which", return_value=None):
                state.record_original(BDF, "0", " ".join(plan["original"]["aliases"]), "0", "", "0", "")
                self.assertEqual(state.unbind_capabilities(BDF), 0)
                saved = state.read_plan(BDF)
                self.assertFalse(saved["cleanup_pending"])
                self.assertEqual(saved["receipts"], receipts)
                self.assertEqual(saved["original"], plan["original"])
                self.assertLessEqual(self.journal.stat().st_size, state.MAX_BYTES)
        self.assertEqual(len(calls), 1)

    def test_gpu_only_snapshot_and_module_arguments(self):
        self.fixture({"nvidia1"})
        result = self.run_reload("debug_name=two words", "dyndbg=+p")
        self.assertEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        for call in self.calls("mountpoint"):
            self.assertEqual(call[:3], ["--nofollow", "-q", "--"], call)
        self.assertEqual(self.calls("insmod"), [[
            "kernel-open/nvidia_rs.ko", "pci_target=" + BDF,
            "runtime_engines=1", "debug_name=two words", "dyndbg=+p",
        ]])
        authentication = [json.loads(line) for line in (self.root / "sudo-auth.jsonl").read_text().splitlines()]
        self.assertEqual(len(authentication), 1, authentication)
        self.assertEqual(authentication[0][:5], [
            "--", "python3", "tools/dev_reload_caps.py", "run", BDF,
        ])
        self.assertEqual(authentication[0][6:], ["--", "debug_name=two words", "dyndbg=+p"])
        self.assertEqual(sum(call[0] == "stop" for call in self.calls("systemctl")), 1)

    def test_uvm_only_snapshot(self):
        self.fixture({"nvidia-uvm"})
        result = self.run_reload("kernel-open/nvidia_rs.ko", "runtime_engines=0")
        self.assertEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assertEqual(self.calls("insmod")[0][-1], "runtime_engines=0")

    def test_empty_snapshot_does_not_touch_aliases(self):
        self.fixture(set())
        self.restrict_capability()
        result = self.run_reload()
        self.assertEqual(result.returncode, 0, result)
        self.assert_helper_selection([])
        self.assertEqual([call[0] for call in self.calls("alias-helper")], ["--unbind-caps", "--reconcile-caps"])
        self.assertTrue((self.root / "caps-reconciled").exists())
        self.assert_caps(241)
        self.assert_restricted_capability(241)
        self.assert_caps_removed_before_core_teardown()
        self.assert_snapshot_restored()

    def test_no_capability_receipts_preserve_deliberately_absent_nodes(self):
        self.fixture(set())
        for minor in (1, 2, 4323):
            (self.root / "dev/nvidia-caps" / f"nvidia-cap{minor}").unlink()
        result = self.run_reload()
        self.assertEqual(result.returncode, 0, result)
        self.assert_caps(None)
        self.assertEqual(self.calls("alias-helper"), [["--unbind-caps"], ["--reconcile-caps", "--only-removed"]])
        self.assert_snapshot_restored()

    def test_subset_capability_retry_does_not_provision_absent_minors(self):
        self.fixture(set(), insmod_failure="nvidia_rs")
        self.restrict_capability()
        caps = self.root / "dev/nvidia-caps"
        for minor in (1, 4323):
            (caps / f"nvidia-cap{minor}").unlink()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        saved = json.loads(self.journal.read_text())
        self.assertEqual(saved["receipts"], [":".join(self.restricted_receipt)])
        self.assertFalse(saved["cleanup_pending"])
        self.retry_config(insmod_failure=None)
        result = self.run_reload()
        self.assertEqual(result.returncode, 0, result)
        node = caps / "nvidia-cap2"
        self.assertEqual(node.read_text(), "241:2\n")
        self.assertEqual(node.stat().st_mode & 0o7777, 0o400)
        self.assertEqual(json.loads((self.root / "caps-owners.json").read_text())["2"], [9123, 9124])
        self.assertEqual({path.name for path in caps.iterdir()}, {"nvidia-cap2"})
        self.assertEqual(self.assert_restore_receipts(["2"], "--reconcile-caps"), [self.restricted_receipt])
        self.assertFalse(self.journal.exists())

    def test_saved_directory_identity_reaches_cleanup_before_any_deletion(self):
        self.fixture({"nvidiactl"}, post_health_failure=True)
        self.restrict_capability()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        saved = json.loads(self.journal.read_text())
        expected = ":".join(saved["receipts"][0].split(":")[-2:])
        self.retry_config(post_health_failure=False, replace_caps_directory_before_unbind=True)
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        caps = self.root / "dev/nvidia-caps"
        replacement = json.loads((self.root / "replacement-cap-identities.json").read_text())
        self.assertEqual({target.name: [target.stat().st_ino, target.stat().st_mode, target.read_text()]
                          for target in caps.iterdir()}, replacement)
        self.assertEqual(self.caps_calls("--unbind-caps"), [["--unbind-caps", "--expect-directory", expected]])
        plan = json.loads(self.journal.read_text())
        self.assertEqual(plan["receipts"], saved["receipts"])
        self.assertFalse(plan["cleanup_pending"])
        self.assertFalse(self.calls("rmmod") + self.calls("insmod"))
        self.assertFalse(self.caps_calls("--reconcile-caps"))
        self.assert_snapshot_restored()

    def test_new_major_refuses_receipts_for_a_replaced_capability_directory(self):
        self.fixture({"nvidiactl", "nvidia1"}, replace_caps_directory_on_load=True)
        self.restrict_capability()
        caps = self.root / "dev/nvidia-caps"
        original = caps.stat()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual((self.root / "caps-major").read_text(), "241\n")
        receipts = self.assert_restore_receipts(["1", "2", "4323"], "--reconcile-caps")
        self.assertEqual(receipts[1], self.restricted_receipt)
        self.assertNotEqual(caps.stat().st_ino, original.st_ino)
        self.assertEqual({path.name for path in caps.iterdir()}, {"replacement-owner"})
        self.assertEqual((caps / "replacement-owner").read_text(), "untouched replacement\n")
        self.assertFalse((self.root / "caps-reconciled").exists())
        self.assert_snapshot_restored()
        self.assertNotIn(["post"], self.calls("health"))
        saved = self.journal.read_bytes()
        self.retry_config(replace_caps_directory_on_load=False)
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(self.events, [])
        self.assertEqual(self.journal.read_bytes(), saved)
        self.assertEqual({path.name for path in caps.iterdir()}, {"replacement-owner"})

    def test_capability_failure_still_restores_all_standard_aliases(self):
        self.fixture({"nvidiactl", "nvidia1", "nvidia-uvm"}, caps_reconcile_failure=True)
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assert_restore_receipts(["1", "2", "4323"], "--reconcile-caps")
        self.assertNotIn(["post"], self.calls("health"))
        self.assert_caps(None)

    def test_missing_uvm_still_restores_control_and_gpu(self):
        self.fixture({"nvidiactl", "nvidia0", "nvidia-uvm"}, missing_aliases=["nvidia-uvm"])
        self.restrict_capability()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assertEqual(set(json.loads((self.root / "mounted.json").read_text())), {"nvidiactl", "nvidia0"})
        self.assertFalse((self.root / "dev/nvidia-uvm").exists())
        self.assert_caps(241)
        self.assert_restricted_capability(241)
        self.assertNotIn(["post"], self.calls("health"))
        self.assertTrue((self.root / "service-active").exists())
        self.assertTrue(self.journal.exists())

    def test_failed_alias_restore_keeps_originally_inactive_persistence_stopped(self):
        self.fixture({"nvidiactl", "nvidia0", "nvidia-uvm"}, missing_aliases=["nvidia-uvm"])
        (self.root / "service-active").unlink()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertTrue(self.journal.exists())
        self.assertFalse((self.root / "service-active").exists())
        self.assertFalse(any(call[0] == "start" for call in self.calls("systemctl")))

    def test_selected_bind_failure_prevents_success(self):
        self.fixture({"nvidia-uvm"}, selected_bind_failure=True)
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assertTrue((self.root / "caps-reconciled").exists())
        self.assertNotIn(["post"], self.calls("health"))

    def test_mountpoint_error_precedes_service_stop(self):
        self.fixture({"nvidia1"}, mountpoint_failure="nvidiactl")
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertFalse(any(call[0] == "stop" for call in self.calls("systemctl")), self.events)
        self.assertFalse(self.calls("alias-helper"), self.events)
        self.assertFalse(self.calls("rmmod") + self.calls("insmod"), self.events)
        self.assertTrue((self.root / "service-active").exists())
        self.assert_snapshot_restored()

    def test_partial_unbind_failure_restores_snapshot_and_service(self):
        self.fixture({"nvidia1", "nvidia-uvm"}, partial_unbind_failure=True)
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assertFalse(self.calls("rmmod") + self.calls("insmod"), self.events)
        self.assertTrue((self.root / "service-active").exists())
        self.assertTrue(any(call[0] == "start" for call in self.calls("systemctl")))
        self.assert_caps(240)
        self.assertFalse(self.caps_calls("--reconcile-caps"))

    def test_alias_failure_preserves_untouched_capability_layout(self):
        self.fixture({"nvidia1", "nvidia-uvm"}, partial_unbind_failure=True)
        caps = self.root / "dev/nvidia-caps"
        (caps / "nvidia-cap1").unlink()
        (caps / "nvidia-cap1").symlink_to(self.root / "sentinel")
        (caps / "nvidia-cap2").unlink()
        (caps / "nvidia-cap4323").write_text("unrelated capability owner\n")
        original = {path: value for path, value in self.node_identity().items() if "/nvidia-caps/" in path}
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_snapshot_restored()
        self.assertEqual(original, {path: value for path, value in self.node_identity().items() if "/nvidia-caps/" in path})
        self.assertEqual((self.root / "sentinel").read_text(), "unrelated device alias target\n")
        self.assertFalse(any(call[0].endswith("caps") for call in self.calls("alias-helper")))

    def test_partial_caps_cleanup_failure_restores_nodes_without_teardown(self):
        self.fixture({"nvidiactl", "nvidia1"}, caps_unbind_failure=True)
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assert_caps(240)
        self.assertFalse(self.calls("rmmod") + self.calls("insmod"), self.events)
        self.assertTrue((self.root / "service-active").exists())
        self.assert_restore_receipts(["1"])
        self.assertFalse(self.caps_calls("--reconcile-caps"))

    def test_foreign_capability_preflight_refuses_before_any_deletion(self):
        self.fixture({"nvidiactl", "nvidia1"})
        caps = self.root / "dev/nvidia-caps"
        foreign = caps / "nvidia-cap1"
        foreign.write_text("239:1\n")
        original = foreign.lstat().st_ino, foreign.read_bytes()
        owned = caps / "nvidia-cap2"
        owned_identity = owned.lstat().st_ino, owned.read_bytes()
        (caps / "nvidia-cap4323").unlink()
        result = self.run_reload()
        self.assertEqual(result.returncode, 7, result)
        self.assert_snapshot_restored()
        self.assertEqual((foreign.lstat().st_ino, foreign.read_bytes()), original)
        self.assertEqual((owned.lstat().st_ino, owned.read_bytes()), owned_identity)
        self.assertEqual((caps / "nvidia-cap2").read_text(), "240:2\n")
        self.assertFalse((caps / "nvidia-cap4323").exists())
        self.assertFalse(self.caps_calls("--restore-caps"))
        self.assertFalse(self.caps_calls("--reconcile-caps"))
        self.assertFalse(self.calls("rmmod") + self.calls("insmod"), self.events)
        self.assertTrue((self.root / "service-active").exists())

    def test_partial_caps_rollback_preserves_local_access_restrictions(self):
        self.fixture({"nvidiactl"}, caps_unbind_failure_after=2)
        node = self.root / "dev/nvidia-caps/nvidia-cap2"
        node.chmod(0o400)
        (node.parent / "nvidia-cap4323").unlink()
        original = node.stat()
        directory = node.parent.stat()
        result = self.run_reload()
        self.assertEqual(result.returncode, 7, result)
        receipt = self.assert_restore_receipts(["1", "2"])[1]
        self.assertEqual(receipt, ["2", "0400", str(original.st_uid), str(original.st_gid),
                                   str(directory.st_dev), str(directory.st_ino)])
        restored = node.stat()
        self.assertEqual((restored.st_mode & 0o7777, restored.st_uid, restored.st_gid),
                         (0o400, original.st_uid, original.st_gid))
        self.assertFalse((node.parent / "nvidia-cap4323").exists())
        self.assert_snapshot_restored()

    def test_caps_rollback_refuses_a_replacement_directory(self):
        self.fixture({"nvidiactl"}, caps_unbind_failure=True, replace_caps_directory=True)
        caps = self.root / "dev/nvidia-caps"
        original_directory = caps.stat()
        result = self.run_reload()
        self.assertEqual(result.returncode, 7, result)
        receipt = self.assert_restore_receipts(["1"])[0]
        self.assertEqual(receipt[-2:], [str(original_directory.st_dev), str(original_directory.st_ino)])
        self.assertNotEqual(caps.stat().st_ino, original_directory.st_ino)
        self.assertEqual({path.name for path in caps.iterdir()}, {"replacement-owner"})
        self.assertEqual((caps / "replacement-owner").read_text(), "untouched replacement\n")
        self.assert_snapshot_restored()

    def test_completed_pci_unbind_failure_restores_display_nodes_and_persistence(self):
        self.fixture({"nvidiactl", "nvidia1", "nvidia-modeset"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"),
                     pci_unbind_failure=True)
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(self.calls("rmmod"), [["nvidia_rs_drm"], ["nvidia_rs_modeset"]])
        self.assertEqual(self.calls("insmod"), [["kernel-open/nvidia_rs_modeset.ko"],
                                               ["kernel-open/nvidia_rs_drm.ko"]])
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assert_caps(240)
        self.assert_restore_receipts(["1", "2", "4323"])
        self.assertFalse(self.caps_calls("--reconcile-caps"))
        self.assertTrue((self.root / "service-active").exists())
        generation = int((self.root / "modeset-generation").read_text())
        self.assertEqual(generation, 2)
        self.assertEqual(json.loads((self.root / "mounted-generations.json").read_text())["nvidia-modeset"], generation)
        restored = max(i for i, event in enumerate(self.events)
                       if event["command"] == "alias-helper")
        restarted = max(i for i, event in enumerate(self.events)
                        if event["command"] == "systemctl" and event["args"][0] == "start")
        self.assertLess(restored, restarted)
        self.assertTrue((self.root / "sys/bus/pci/drivers/nvidia_rs" / BDF).exists())
        self.assertNotIn(["post"], self.calls("health"))

    def test_completed_unbind_recovery_continues_after_display_and_alias_failures(self):
        self.fixture({"nvidiactl", "nvidia1", "nvidia-uvm", "nvidia-modeset"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"),
                     pci_unbind_failure=True, insmod_failure="nvidia_rs_modeset",
                     missing_aliases=["nvidia-uvm"])
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(self.calls("insmod"), [["kernel-open/nvidia_rs_modeset.ko"]])
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assertEqual(set(json.loads((self.root / "mounted.json").read_text())), {"nvidiactl", "nvidia1"})
        self.assert_caps(240)
        self.assert_restore_receipts(["1", "2", "4323"])
        self.assertTrue((self.root / "service-active").exists())
        self.assertIn("failed to restore display modules", result.stderr)
        self.assertIn("failed to restore all original device nodes", result.stderr)
        self.assertNotIn(["nvidia_rs"], self.calls("rmmod"))

    def test_successful_unbind_command_that_stays_bound_restores_inactive_service_state(self):
        self.fixture({"nvidiactl", "nvidia-modeset"}, modules=("nvidia_rs_modeset",),
                     pci_unbind_still_bound=True)
        (self.root / "service-active").unlink()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(self.calls("rmmod"), [["nvidia_rs_modeset"]])
        self.assertEqual(self.calls("insmod"), [["kernel-open/nvidia_rs_modeset.ko"]])
        self.assert_snapshot_restored()
        self.assert_caps(240)
        self.assertFalse((self.root / "service-active").exists())
        self.assertFalse(any(call[0] == "start" for call in self.calls("systemctl")))

    def test_drm_unload_failure_restores_exact_snapshot(self):
        self.fixture({"nvidia1"}, modules=("nvidia_rs_drm",), rmmod_failure="nvidia_rs_drm")
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--bind"])
        self.assert_snapshot_restored()
        self.assertEqual(self.calls("rmmod"), [["nvidia_rs_drm"]])
        self.assertTrue((self.root / "service-active").exists())
        self.assertFalse(any(call[0].endswith("caps") for call in self.calls("alias-helper")))
        self.assert_caps(240)

    def test_modeset_unload_failure_restores_exact_snapshot(self):
        self.fixture({"nvidia-uvm"}, modules=("nvidia_rs_drm", "nvidia_rs_modeset"), rmmod_failure="nvidia_rs_modeset")
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--bind"])
        self.assert_snapshot_restored()
        self.assertEqual(self.calls("rmmod"), [["nvidia_rs_drm"], ["nvidia_rs_modeset"]])
        self.assertEqual(self.calls("insmod"), [["kernel-open/nvidia_rs_drm.ko"]])
        self.assertTrue((self.root / "service-active").exists())
        self.assertFalse(any(call[0].endswith("caps") for call in self.calls("alias-helper")))
        self.assert_caps(240)

    def test_failed_replacement_has_no_stale_capability_nodes(self):
        self.fixture({"nvidiactl", "nvidia0"}, insmod_failure="nvidia_rs")
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind"])
        self.assert_caps_removed_before_core_teardown()
        self.assert_caps(None)
        self.assertFalse((self.root / "caps-major").exists())
        self.assertFalse(self.caps_calls("--reconcile-caps"))
        self.assertNotIn(["post"], self.calls("health"))
        self.assertFalse((self.root / "service-active").exists())
        self.assertTrue(self.journal.exists())

    def test_failed_core_load_retry_preserves_capability_restrictions(self):
        self.fixture({"nvidiactl", "nvidia1", "nvidia-uvm", "nvidia-modeset"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"), insmod_failure="nvidia_rs")
        self.original_display_parameters()
        self.restrict_capability()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        saved = json.loads(self.journal.read_text())
        self.assertFalse(saved["cleanup_pending"])
        self.assertEqual(saved["receipts"][1].split(":"), self.restricted_receipt)
        self.assertEqual(self.journal.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.journal.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.journal.parent / "lock").stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.root / "sys/module/nvidia_rs").exists())
        self.assertEqual(saved["original"]["aliases"], sorted(self.wanted))
        self.assertTrue(saved["original"]["persistence_active"])
        self.retry_config(insmod_failure=None)
        result = self.run_reload()
        self.assertEqual(result.returncode, 0, result)
        self.assert_restricted_capability(241)
        self.assert_helper_selection(["--bind"])
        self.assert_snapshot_restored()
        self.assert_original_display_restored()
        self.assertTrue((self.root / "service-active").exists())
        self.assertEqual(self.caps_calls("--reconcile-caps")[0][2:], saved["receipts"])
        self.assertFalse(self.journal.exists())

    def test_retry_replays_saved_uvm_sysfs_compat(self):
        self.fixture({"nvidia-uvm"}, insmod_failure="nvidia_rs")
        parameter = self.root / "sys/module/nvidia_rs/parameters/uvm_sysfs_compat"
        parameter.parent.mkdir()
        parameter.write_text("Y\n")
        self.assertNotEqual(self.run_reload().returncode, 0)
        self.assertIn("uvm_sysfs_compat=1", self.calls("insmod")[0])
        self.assertFalse(parameter.exists())
        self.assertIs(json.loads(self.journal.read_text())["original"].get("uvm_sysfs_compat"), True)
        self.retry_config(insmod_failure=None)
        result = self.run_reload()
        self.assertEqual(result.returncode, 0, result)
        self.assertIn("uvm_sysfs_compat=1", self.calls("insmod")[0])
        self.assertFalse(self.journal.exists())

    def test_retry_explicit_uvm_sysfs_compat_overrides_saved_default(self):
        self.fixture({"nvidia-uvm"}, insmod_failure="nvidia_rs")
        parameter = self.root / "sys/module/nvidia_rs/parameters/uvm_sysfs_compat"
        parameter.parent.mkdir()
        parameter.write_text("Y\n")
        self.assertNotEqual(self.run_reload().returncode, 0)
        self.retry_config(insmod_failure=None)
        result = self.run_reload("uvm_sysfs_compat=0")
        self.assertEqual(result.returncode, 0, result)
        args = self.calls("insmod")[0]
        self.assertIn("uvm_sysfs_compat=1", args)
        self.assertEqual(args[-1], "uvm_sysfs_compat=0")

    def test_retry_preserves_disabled_uvm_sysfs_compat(self):
        self.fixture(set(), insmod_failure="nvidia_rs")
        parameter = self.root / "sys/module/nvidia_rs/parameters/uvm_sysfs_compat"
        parameter.parent.mkdir()
        parameter.write_text("N\n")
        self.assertNotEqual(self.run_reload().returncode, 0)
        self.assertIs(json.loads(self.journal.read_text())["original"].get("uvm_sysfs_compat"), False)
        self.retry_config(insmod_failure=None)
        result = self.run_reload()
        self.assertEqual(result.returncode, 0, result)
        self.assertIn("uvm_sysfs_compat=0", self.calls("insmod")[0])

    def test_post_health_retry_retains_the_first_receipt_metadata(self):
        self.fixture(set(), post_health_failure=True)
        self.restrict_capability()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_restricted_capability(241)
        original = json.loads(self.journal.read_text())["receipts"]
        # Model a later udev pass applying defaults. Recovery must keep the
        # original receipt, instead of replacing it with this newer metadata.
        (self.root / "dev/nvidia-caps/nvidia-cap2").chmod(0o444)
        (self.root / "caps-owners.json").write_text(json.dumps({"2": [os.geteuid(), os.getegid()]}))
        self.retry_config(post_health_failure=False)
        result = self.run_reload()
        self.assertEqual(result.returncode, 0, result)
        self.assert_restricted_capability(241)
        self.assertEqual(self.caps_calls("--reconcile-caps")[0][2:], original)
        self.assertFalse(self.journal.exists())

    def test_empty_receipt_record_allows_a_corrected_preflight_retry(self):
        self.fixture(set())
        self.restrict_capability()
        foreign = self.root / "dev/nvidia-caps/nvidia-cap1"
        foreign.write_text("239:1\n")
        result = self.run_reload()
        self.assertEqual(result.returncode, 7, result)
        saved = json.loads(self.journal.read_text())
        self.assertEqual(saved["receipts"], [])
        self.assertFalse(saved["cleanup_pending"])
        foreign.write_text("240:1\n")
        self.retry_config()
        result = self.run_reload()
        self.assertEqual(result.returncode, 0, result)
        self.assert_restricted_capability(241)
        self.assertFalse(self.journal.exists())

    def exercise_uncertain_capability_cleanup(self, **config):
        self.fixture(set(), **config)
        self.restrict_capability()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        saved = self.journal.read_bytes()
        self.assertTrue(json.loads(saved)["cleanup_pending"])
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap2").exists())
        self.assertFalse(self.calls("rmmod") + self.calls("insmod"))
        self.assertFalse(self.caps_calls("--restore-caps") + self.caps_calls("--reconcile-caps"))
        self.assertFalse((self.root / "pwned").exists())
        self.retry_config(caps_unbind_interrupted_after=None, caps_invalid_receipt_after=None)
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertIn("cleanup was interrupted", result.stderr)
        self.assertEqual(self.calls("health"), [["pre"]])
        self.assertFalse(self.calls("alias-helper") + self.calls("rmmod") + self.calls("insmod") + self.calls("tee"))
        self.assertTrue((self.root / "service-active").exists())
        self.assertEqual(self.journal.read_bytes(), saved)
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap2").exists())

    def test_interrupted_cleanup_retains_its_pending_fence(self):
        self.exercise_uncertain_capability_cleanup(caps_unbind_interrupted_after=2)

    def test_invalid_cleanup_output_never_authorizes_defaults(self):
        self.exercise_uncertain_capability_cleanup(caps_invalid_receipt_after=2)

    def test_oversized_cleanup_output_never_authorizes_defaults(self):
        self.exercise_uncertain_capability_cleanup(caps_invalid_receipt_after=2, caps_invalid_receipt="x" * 4097)

    def exercise_uncertain_capability_restoration(self, **config):
        self.fixture({"nvidiactl", "nvidia1", "nvidia-uvm", "nvidia-modeset"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"),
                     caps_invalid_receipt_after=2, **config)
        self.restrict_capability()
        result = self.run_reload()
        self.assertEqual(result.returncode, 2, result)
        self.assertTrue(json.loads(self.journal.read_text())["cleanup_pending"])
        self.assertEqual(self.calls("rmmod"), [["nvidia_rs_drm"], ["nvidia_rs_modeset"]])
        self.assertEqual([call[0] for call in self.calls("alias-helper") if call[0].endswith("caps")],
                         ["--unbind-caps"])
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assertFalse(self.calls("tee"))
        self.assertTrue((self.root / "service-active").exists())
        self.assertNotIn(["post"], self.calls("health"))
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap1").exists())
        self.assertFalse((self.root / "dev/nvidia-caps/nvidia-cap2").exists())
        self.assertEqual((self.root / "dev/nvidia-caps/nvidia-cap4323").read_text(), "240:4323\n")
        return result

    def test_uncertain_receipts_restore_display_aliases_and_original_persistence(self):
        self.exercise_uncertain_capability_restoration()
        self.assertEqual(self.calls("insmod"), [["kernel-open/nvidia_rs_modeset.ko"],
                                               ["kernel-open/nvidia_rs_drm.ko"]])
        self.assert_snapshot_restored()
        self.assertTrue((self.root / "sys/module/nvidia_rs_modeset").exists())
        self.assertTrue((self.root / "sys/module/nvidia_rs_drm").exists())
        generation = int((self.root / "modeset-generation").read_text())
        self.assertEqual(generation, 2)
        self.assertEqual(json.loads((self.root / "mounted-generations.json").read_text())["nvidia-modeset"], generation)

    def test_uncertain_receipt_recovery_continues_after_display_and_alias_failures(self):
        result = self.exercise_uncertain_capability_restoration(
            insmod_failure="nvidia_rs_modeset", missing_aliases=["nvidia-uvm"])
        self.assertEqual(self.calls("insmod"), [["kernel-open/nvidia_rs_modeset.ko"]])
        self.assertEqual(set(json.loads((self.root / "mounted.json").read_text())), {"nvidiactl", "nvidia1"})
        self.assertIn("failed to restore display modules", result.stderr)
        self.assertIn("failed to restore all original device aliases", result.stderr)

    def test_state_killed_after_cleanup_recovers_original_resources_on_next_invocation(self):
        self.fixture({"nvidiactl", "nvidia1", "nvidia-uvm", "nvidia-modeset"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"),
                     kill_state_after_caps_helper=True)
        self.original_display_parameters()
        self.restrict_capability()
        result = self.run_reload("debug_name=two words")
        self.assertEqual(result.returncode, 137, result)
        self.assertEqual((self.root / "state-killed-after-helper").read_text(), "0")
        saved = self.journal.read_bytes()
        plan = json.loads(saved)
        self.assertTrue(plan["cleanup_pending"])
        self.assertEqual(plan["original"]["aliases"], sorted(self.wanted))
        self.assertTrue(plan["original"]["persistence_active"])
        self.assertEqual(plan["original"]["modeset"],
                         {"loaded": True, "parameters": {"virtual_display": "1", "max_alloc_mb": "256"}})
        self.assertEqual(plan["original"]["drm"],
                         {"loaded": True, "parameters": {"modeset": "1", "fbdev": "0", "compat_drm_name": "1"}})
        self.assertEqual(json.loads((self.root / "mounted.json").read_text()), [])
        self.assertFalse((self.root / "service-active").exists())
        self.assertFalse((self.root / "sys/module/nvidia_rs_modeset").exists())
        self.assertFalse((self.root / "sys/module/nvidia_rs_drm").exists())
        self.assert_caps(None)
        with (self.journal.parent / "lock").open("r+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Recovery does not need a new core image. A missing display image must
        # still allow healthy aliases and the original service to recover.
        (self.root / "kernel-open/nvidia_rs.ko").unlink()
        modeset = self.root / "kernel-open/nvidia_rs_modeset.ko"
        saved_image = modeset.read_text()
        modeset.unlink()
        self.retry_config(kill_state_after_caps_helper=False)
        result = self.run_reload()
        self.assertEqual(result.returncode, 2, result)
        self.assertEqual(set(json.loads((self.root / "mounted.json").read_text())), self.wanted - {"nvidia-modeset"})
        self.assertTrue((self.root / "service-active").exists())
        self.assertFalse(self.calls("rmmod") + self.calls("tee"))
        self.assertEqual(self.calls("health"), [["pre"]])
        self.assertFalse(any(call[0] != "--bind" for call in self.calls("alias-helper")))
        self.assertEqual(self.journal.read_bytes(), saved)
        self.assert_caps(None)
        modeset.write_text(saved_image)
        self.retry_config()
        result = self.run_reload()
        self.assertEqual(result.returncode, 2, result)
        self.assert_original_display_restored()
        self.assert_snapshot_restored()
        self.assertTrue((self.root / "service-active").exists())
        self.assertFalse(self.calls("rmmod") + self.calls("tee"))
        self.assertFalse(any(call[0] != "--bind" for call in self.calls("alias-helper")))
        self.assertEqual(self.journal.read_bytes(), saved)
        self.assert_caps(None)
        # A later external unbind must not turn this recovery-only path into
        # a new GPU binding or module-loading transaction.
        (self.root / "sys/bus/pci/drivers/nvidia_rs" / BDF).unlink()
        self.retry_config()
        result = self.run_reload()
        self.assertEqual(result.returncode, 2, result)
        self.assertFalse(self.calls("insmod") + self.calls("rmmod") + self.calls("alias-helper") + self.calls("systemctl"))
        self.assertEqual(self.journal.read_bytes(), saved)

    def test_invalid_capability_journal_refuses_before_mutation(self):
        self.fixture(set(), insmod_failure="nvidia_rs")
        self.restrict_capability()
        self.assertNotEqual(self.run_reload().returncode, 0)
        saved = self.journal.read_bytes()
        valid = json.loads(saved)
        variants = []
        for field, value in (
            ("schema", True), ("bdf", "0000:02:00.0"), ("boot_id", "other-boot"),
            ("kernel_release", "other-kernel"), ("cleanup_pending", 1),
            ("receipts", "2:0400:0:0:1:1"),
            ("receipts", ["2:0400:0:0:1:1", "2:0400:0:0:1:1"]),
            ("receipts", ["1:0400:0:0:1:1", "2:0400:0:0:1:2"]),
            ("receipts", ["2:0400:4294967295:0:1:1"]),
            ("receipts", ["2:0400:0:0:18446744073709551616:1"]),
            ("receipts", ["2:0400:0:0:1:0"]),
            ("receipts", ["2:0400:0:0:1:$(touch pwned)"]),
            ("original", None),
            ("original", {**valid["original"], "aliases": ["../nvidiactl"]}),
            ("original", {**valid["original"], "aliases": ["nvidiactl", "nvidiactl"]}),
            ("original", {**valid["original"], "persistence_active": 1}),
            ("original", {**valid["original"], "uvm_sysfs_compat": 1}),
            ("original", {**valid["original"], "modeset": {"loaded": True, "parameters": {"max_alloc_mb": "$(touch pwned)"}}}),
            ("original", {**valid["original"], "drm": {"loaded": True, "parameters": {"modeset": "2"}}}),
            ("command", "touch pwned"),
        ):
            changed = dict(valid)
            changed[field] = value
            variants.append(json.dumps(changed).encode())
        legacy = {key: value for key, value in valid.items() if key != "original"}
        legacy["schema"] = 1
        variants.extend((json.dumps(legacy).encode(), saved.replace(b'"schema": 2', b'"schema": 2, "schema": 2'),
                         b" " * 8193, bytes([255]), b"[" * 2000))
        for invalid in variants:
            with self.subTest(data=invalid[:70]):
                self.journal.write_bytes(invalid)
                self.retry_config(insmod_failure=None)
                result = self.run_reload()
                self.assertNotEqual(result.returncode, 0, result)
                self.assertEqual(self.events, [])
                self.assertEqual(self.journal.read_bytes(), invalid)
                self.assertFalse((self.root / "pwned").exists())

    def test_unsafe_capability_journal_refuses_without_blocking(self):
        self.fixture(set(), insmod_failure="nvidia_rs")
        self.assertNotEqual(self.run_reload().returncode, 0)
        saved = self.journal.read_bytes()
        outside = self.root / "untrusted-journal"
        for kind in ("mode", "symlink", "hardlink", "fifo"):
            with self.subTest(kind=kind):
                self.journal.unlink()
                outside.unlink(missing_ok=True)
                outside.write_bytes(saved)
                outside.chmod(0o600)
                if kind == "mode":
                    self.journal.write_bytes(saved)
                    self.journal.chmod(0o666)
                elif kind == "symlink":
                    self.journal.symlink_to(outside)
                elif kind == "hardlink":
                    os.link(outside, self.journal)
                else:
                    os.mkfifo(self.journal, 0o600)
                self.retry_config(insmod_failure=None)
                started = time.monotonic()
                result = self.run_reload()
                self.assertNotEqual(result.returncode, 0, result)
                self.assertLess(time.monotonic() - started, 3)
                self.assertEqual(self.events, [])
                self.assertEqual(outside.read_bytes(), saved)

    def test_legacy_journal_refuses_before_teardown(self):
        self.fixture(set())
        legacy = self.root / "run/nvidia-rs-dev-reload"
        legacy.mkdir(mode=0o700)
        journal = legacy / "journal.json"
        journal.write_text("original legacy recovery")
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertIn("legacy recovery journal", result.stderr)
        self.assertEqual(self.events, [])
        self.assertEqual(journal.read_text(), "original legacy recovery")
        self.assertFalse(self.journal.exists())

    def test_legacy_lock_refuses_before_teardown(self):
        self.fixture(set())
        legacy = self.root / "run/nvidia-rs-dev-reload"
        legacy.mkdir(mode=0o700)
        fd = os.open(legacy / "lock", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.run_reload()
            self.assertNotEqual(result.returncode, 0, result)
            self.assertIn("legacy reload transaction is still running", result.stderr)
            self.assertEqual(self.events, [])
            self.assertFalse(self.journal.exists())
        finally:
            os.close(fd)

    def test_legacy_dangling_journal_refuses_before_teardown(self):
        self.fixture(set())
        legacy = self.root / "run/nvidia-rs-dev-reload"
        legacy.mkdir(mode=0o700)
        (legacy / "journal.json").symlink_to(legacy / "absent")
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertIn("legacy recovery journal", result.stderr)
        self.assertEqual(self.events, [])
        self.assertFalse(self.journal.exists())

    def test_unsafe_capability_lock_and_directory_refuse_before_commands(self):
        self.fixture(set())
        self.journal.parent.mkdir(mode=0o700)
        lock = self.journal.parent / "lock"
        for kind in ("lock-mode", "lock-link", "directory-mode"):
            with self.subTest(kind=kind):
                lock.unlink(missing_ok=True)
                lock.write_text("")
                lock.chmod(0o600)
                self.journal.parent.chmod(0o700)
                if kind == "lock-mode":
                    lock.chmod(0o666)
                elif kind == "lock-link":
                    lock.unlink()
                    target = self.root / "untrusted-lock"
                    target.write_text("")
                    target.chmod(0o600)
                    lock.symlink_to(target)
                else:
                    self.journal.parent.chmod(0o755)
                result = self.run_reload()
                self.assertNotEqual(result.returncode, 0, result)
                self.assertEqual(self.events, [])
                self.assertFalse(self.journal.exists())
        self.journal.parent.chmod(0o700)

    def exercise_core_timeout_recovery(self, command, *, cancel=False):
        delay = {"delayed_rmmod": "nvidia_rs"} if command == "rmmod" else {"delayed_pci_unbind": True}
        self.fixture(set(), fast_poll=not cancel, ignore_worker_term=cancel, **delay)
        self.restrict_capability()
        stdout = self.root / "timeout.stdout"
        stderr = self.root / "timeout.stderr"
        arguments = [self.shell, str(self.script)]
        marker = "rmmod" if command == "rmmod" else "unbind"
        release = self.root / ("release-" + marker)
        with stdout.open("w") as output, stderr.open("w") as errors:
            process = subprocess.Popen(arguments, cwd=self.root, env=self.environment(),
                                       stdout=output, stderr=errors, start_new_session=True)
            try:
                if cancel:
                    ready = self.root / ("delayed-" + marker + "-ready")
                    deadline = time.monotonic() + 5
                    while not ready.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(ready.exists(), stdout.read_text() + stderr.read_text())
                    supervisor = int((self.root / "supervisor-process").read_text())
                    os.kill(supervisor, signal.SIGTERM)
                    try:
                        status = process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.fail("cancelled supervisor waited for the wedged worker instead of returning")
                    self.assertEqual(status, 128 + signal.SIGTERM, stdout.read_text() + stderr.read_text())
                else:
                    status = process.wait(timeout=10)
                    self.assertIn("has not returned after 60 s", stdout.read_text())
                self.assertNotEqual(status, 0, stdout.read_text() + stderr.read_text())
                worker = int((self.root / ("delayed-" + marker + "-ready")).read_text())
                os.kill(worker, 0)
                self.assertFalse((self.root / ("delayed-" + marker + "-done")).exists())
                saved = self.journal.read_bytes()
                plan = json.loads(saved)
                self.assertFalse(plan["cleanup_pending"])
                self.assertEqual(plan["receipts"][1].split(":"), self.restricted_receipt)
                for path in (self.journal.parent / "lock", self.root / "run/nvdriver-lifecycle/lock",
                             self.root / "run/nvidia-rs-dev-reload/lock"):
                    with path.open("r+") as lock:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                before = (self.root / "commands.jsonl").read_bytes()
                refused = self.run_reload()
                self.assertNotEqual(refused.returncode, 0, refused)
                self.assertIn("transaction is still running", refused.stderr)
                self.assertEqual((self.root / "commands.jsonl").read_bytes(), before)
                self.assertEqual(self.journal.read_bytes(), saved)
                self.assert_caps(None)
                release.touch()
                self.wait_for_worker_release(marker)
            finally:
                release.touch()
                for group in (self.root / "body-process-group",):
                    if group.exists():
                        try:
                            os.killpg(int(group.read_text()), signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=5)
        self.retry_config(delayed_rmmod=None, delayed_pci_unbind=False)
        result = self.run_reload()
        self.assertEqual(result.returncode, 0, result)
        self.assert_restricted_capability(241)
        self.assertFalse(self.journal.exists())

    def test_pci_timeout_blocks_concurrent_reload_and_preserves_receipts(self):
        self.exercise_core_timeout_recovery("unbind")

    def test_core_timeout_blocks_concurrent_reload_and_preserves_receipts(self):
        self.exercise_core_timeout_recovery("rmmod")

    def test_cancelled_supervisor_returns_while_worker_retains_lock(self):
        self.exercise_core_timeout_recovery("rmmod", cancel=True)

    def test_real_caps_helper_signal_keeps_the_upstream_recovery_fence(self) -> None:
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
            Path(__file__).with_name("test_bind_dev_nodes_selection.py"),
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
        state_source = Path(os.environ.get("NV_RELOAD_CAPS_HELPER", SOURCE.with_name("dev_reload_caps.py")))
        state = load_module("reload_real_caps_state", state_source)
        state.OWNER_UID = os.geteuid()
        state.STATE_DIR = nodes.root / "run/nvdriver-dev-reload-caps"
        state.LEGACY_DIR = nodes.root / "run/nvidia-rs-dev-reload"
        state.STATE_DIR.mkdir(parents=True, mode=0o700)
        state.LIFECYCLE_DIR = nodes.root / "run/nvdriver-lifecycle"
        state.LIFECYCLE_DIR.mkdir(mode=0o700)
        state.DEV_DIR = nodes.root / "dev"
        state.INSTALLED_HELPER = nodes.root / "usr/local/sbin/nvdriver-bind-dev-nodes"
        state.MANAGED_UNIT = nodes.root / "etc/systemd/system/nvdriver-devnodes.service"
        state.UNIT_SEARCH_DIRS = tuple(nodes.root / path for path in (
            "etc/systemd/system", "run/systemd/system", "usr/lib/systemd/system", "lib/systemd/system"))
        state.BOOT_ID = nodes.root / "boot-id"
        state.BOOT_ID.write_text("00000000-1111-2222-3333-444444444444\n")
        with self.fixture_locks(state, os.O_EXCL) as (lifecycle_lock, lock, legacy_fd):
            nodes.env[state.LEGACY_LOCK_ENV] = str(legacy_fd)
            nodes.env[state.LOCK_ENV] = str(lock)
            nodes.env[state.LIFECYCLE_LOCK_ENV] = str(lifecycle_lock)
            previous_directory = Path.cwd()
            try:
                with mock.patch.dict(os.environ, nodes.env, clear=True):
                    os.chdir(nodes.root)
                    # This helper-only harness has no systemd deployment. Keep
                    # detection local; never inspect the test runner's services.
                    with mock.patch.object(state.shutil, "which", return_value=None):
                        state.record_original(BDF, "0", "", "0", "", "0", "")
                    with self.assertRaisesRegex(state.Refusal, "terminated without confirming complete receipts"):
                        state.unbind_capabilities(BDF)
                    journal = state.STATE_DIR / "journal.json"
                    saved = journal.read_bytes()
                    plan = json.loads(saved)
                    self.assertEqual(plan["receipts"], [first_receipt])
                    self.assertTrue(plan["cleanup_pending"])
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

    def test_failed_core_unload_recreates_caps_for_the_loaded_driver(self):
        self.fixture({"nvidiactl", "nvidia1", "nvidia-modeset"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"), rmmod_failure="nvidia_rs")
        self.original_display_parameters()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assert_caps_removed_before_core_teardown()
        self.assert_caps(240)
        self.assert_original_display_restored()
        self.assertTrue((self.root / "service-active").exists())
        self.assertTrue(json.loads(self.journal.read_text())["original"]["persistence_active"])

    def test_settled_core_unload_recovery_continues_after_display_and_alias_failures(self):
        self.fixture({"nvidiactl", "nvidia1", "nvidia-uvm", "nvidia-modeset"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"), rmmod_failure="nvidia_rs",
                     insmod_failure="nvidia_rs_modeset", missing_aliases=["nvidia-uvm"])
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(self.calls("insmod"), [["kernel-open/nvidia_rs_modeset.ko"]])
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assertEqual(set(json.loads((self.root / "mounted.json").read_text())), {"nvidiactl", "nvidia1"})
        self.assert_caps(240)
        self.assertTrue((self.root / "service-active").exists())
        self.assertTrue(self.journal.exists())
        self.assertNotIn(["post"], self.calls("health"))

    def test_partial_display_load_failure_restores_healthy_core_aliases(self):
        self.fixture({"nvidiactl", "nvidia0", "nvidia-uvm", "nvidia-modeset"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"),
                     insmod_failure="nvidia_rs_modeset")
        self.restrict_capability()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assertEqual(set(json.loads((self.root / "mounted.json").read_text())),
                         {"nvidiactl", "nvidia0", "nvidia-uvm"})
        self.assertNotIn(["kernel-open/nvidia_rs_drm.ko"], self.calls("insmod"))
        self.assert_caps(241)
        self.assert_restricted_capability(241)
        self.assertNotIn(["post"], self.calls("health"))
        self.assertTrue((self.root / "service-active").exists())
        self.assertTrue(self.journal.exists())

    def test_drm_load_failure_restores_available_aliases_and_caps(self):
        self.fixture({"nvidiactl", "nvidia0", "nvidia-modeset"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"),
                     insmod_failure="nvidia_rs_drm")
        self.restrict_capability()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assert_caps(241)
        self.assert_restricted_capability(241)
        self.assertNotIn(["post"], self.calls("health"))
        self.assertTrue((self.root / "service-active").exists())
        self.assertTrue(self.journal.exists())

    def test_udev_failure_still_restores_available_aliases_and_caps(self):
        self.fixture({"nvidiactl", "nvidia1", "nvidia-uvm"}, udev_failure=True)
        self.restrict_capability()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assert_snapshot_restored()
        self.assert_caps(241)
        self.assert_restricted_capability(241)
        self.assertNotIn(["post"], self.calls("health"))
        self.assertTrue((self.root / "service-active").exists())
        self.assertTrue(self.journal.exists())

    def test_initial_holder_prevents_display_removal(self):
        self.fixture({"nvidiactl", "nvidia1"}, modules=("nvidia_rs_drm", "nvidia_rs_modeset"),
                     holder_before_display=True)
        original = self.node_identity()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(self.node_identity(), original)
        self.assertFalse(self.calls("rmmod") + self.calls("insmod") + self.calls("alias-helper"))
        self.assertTrue((self.root / "service-active").exists())
        self.assertFalse(self.journal.exists(), "fresh unmodified transaction must not block normal provisioning")

    def test_holder_refusal_keeps_failed_service_recovery_and_existing_plan(self):
        self.fixture({"nvidiactl", "nvidia1"}, holder_before_display=True, service_start_inactive=True)
        original = self.node_identity()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertFalse((self.root / "service-active").exists())
        saved = self.journal.read_bytes()
        self.assertTrue(json.loads(saved)["original"]["persistence_active"])
        self.retry_config(service_start_inactive=False)
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertTrue((self.root / "service-active").exists())
        self.assertEqual(self.node_identity(), original)
        self.assertEqual(self.journal.read_bytes(), saved, "an earlier plan is never retired by this refusal")
        self.assertFalse(self.calls("rmmod") + self.calls("insmod") + self.calls("alias-helper"))

    def test_holder_retirement_requires_confirmed_inactive_original_service(self):
        self.fixture({"nvidia1"}, holder_before_display=True)
        (self.root / "service-active").unlink()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertFalse(self.journal.exists())
        self.retry_config(service_query_failure_after_stop=True)
        (self.root / "service-stop-count").unlink()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertTrue(self.journal.exists(), "failed state inspection must retain the fresh plan")
        self.assertFalse(json.loads(self.journal.read_text())["original"]["persistence_active"])
        self.assertFalse((self.root / "service-active").exists())

    def test_fresh_persistence_query_failure_refuses_without_inventing_inactive_state(self):
        self.fixture({"nvidiactl", "nvidia1"}, persistence_query_failure=True)
        original = self.node_identity()
        result = self.run_reload()
        self.assertEqual(result.returncode, 2, result)
        self.assertIn("cannot inspect the original persistence service state", result.stderr)
        self.assertTrue((self.root / "service-active").exists())
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.node_identity(), original)
        self.assert_no_teardown()

    def test_failed_persistence_service_is_saved_as_inactive(self):
        self.fixture({"nvidiactl", "nvidia1"}, persistence_active_state="failed", post_health_failure=True)
        (self.root / "service-active").unlink()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertTrue(self.journal.is_file(), result)
        self.assertFalse(json.loads(self.journal.read_text())["original"]["persistence_active"])
        self.assertIn(["nvidia_rs"], self.calls("rmmod"))
        self.assert_snapshot_restored()
        self.retry_config(post_health_failure=False)
        result = self.run_reload()
        self.assertEqual(result.returncode, 0, result)
        self.assertFalse(self.journal.exists())
        self.assertFalse((self.root / "service-active").exists())
        self.assertFalse(any(call[0] == "start" for call in self.calls("systemctl")))

    def test_transitional_or_unsupported_persistence_state_still_refuses(self):
        self.fixture({"nvidia1"})
        original = self.node_identity()
        for load_state, active_state in (("loaded", "activating"), ("loaded", "deactivating"),
                                         ("loaded", "reloading"), ("error", "inactive")):
            with self.subTest(load=load_state, active=active_state):
                self.retry_config(persistence_load_state=load_state, persistence_active_state=active_state)
                result = self.run_reload()
                self.assertEqual(result.returncode, 2, result)
                self.assertFalse(self.journal.exists())
                self.assertEqual(self.node_identity(), original)
                self.assert_no_teardown()

    def test_absent_persistence_service_allows_fresh_holder_journal_retirement(self):
        self.fixture({"nvidia1"}, holder_before_display=True, persistence_load_state="not-found")
        (self.root / "service-active").unlink()
        result = self.run_reload()
        self.assertEqual(result.returncode, 1, result)
        self.assertFalse(self.journal.exists())
        self.assertFalse((self.root / "service-active").exists())
        self.assertFalse(self.calls("rmmod") + self.calls("insmod") + self.calls("alias-helper"))
        self.assertFalse(any(call[0] == "start" for call in self.calls("systemctl")))

    def test_retry_refuses_display_dependencies_missing_from_original_plan(self):
        self.fixture({"nvidiactl", "nvidia1"}, post_health_failure=True)
        self.assertNotEqual(self.run_reload().returncode, 0)
        saved = self.journal.read_bytes()
        self.assertFalse(json.loads(saved)["original"]["modeset"]["loaded"])
        (self.root / "sys/bus/pci/drivers/nvidia_rs" / BDF).symlink_to(self.root / "sys/bus/pci/devices" / BDF)
        original = self.node_identity()
        for module in ("nvidia_rs_modeset", "nvidia_rs_drm"):
            with self.subTest(module=module):
                directory = self.root / "sys/module" / module
                directory.mkdir()
                self.retry_config(post_health_failure=False)
                result = self.run_reload()
                self.assertEqual(result.returncode, 2, result)
                self.assertIn("not in the original reload plan", result.stderr)
                self.assertTrue(directory.exists())
                self.assertTrue((self.root / "sys/bus/pci/drivers/nvidia_rs" / BDF).exists())
                self.assertEqual(self.journal.read_bytes(), saved)
                self.assertEqual(self.node_identity(), original)
                self.assert_no_teardown()
                directory.rmdir()

    def test_late_display_dependency_refuses_before_aliases_caps_or_pci_teardown(self):
        self.fixture({"nvidiactl", "nvidia1"}, load_display_on_stop_at=1, late_display_module="nvidia_rs_modeset")
        original = self.node_identity()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertIn("live display module remains", result.stderr)
        self.assertFalse(self.calls("rmmod") + self.calls("insmod") + self.calls("tee"))
        self.assertTrue((self.root / "sys/bus/pci/drivers/nvidia_rs" / BDF).exists())
        self.assertTrue((self.root / "sys/module/nvidia_rs_modeset").exists())
        self.assertTrue((self.root / "service-active").exists())
        self.assertFalse(any(call[0] != "--bind" for call in self.calls("alias-helper")))
        self.assertEqual(self.node_identity(), original)
        self.assert_snapshot_restored()
        self.assertFalse(json.loads(self.journal.read_text())["original"]["modeset"]["loaded"])

    def test_display_removal_requires_restored_active_persistence(self):
        self.fixture({"nvidiactl", "nvidia1"}, modules=("nvidia_rs_drm",),
                     service_start_inactive=True)
        original = self.node_identity()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertIn("failed to restore the active persistence service", result.stderr)
        self.assertEqual(self.node_identity(), original)
        self.assertFalse(self.calls("rmmod") + self.calls("insmod") + self.calls("alias-helper"))

    def assert_post_display_refusal_restores_state(self, **config):
        self.fixture({"nvidiactl", "nvidia-modeset", "nvidia1"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"), **config)
        original = self.node_identity()
        result = self.run_reload()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(self.node_identity(), original)
        self.assertEqual(self.calls("rmmod"), [["nvidia_rs_drm"], ["nvidia_rs_modeset"]])
        self.assertEqual(self.calls("insmod"), [["kernel-open/nvidia_rs_modeset.ko"],
                                               ["kernel-open/nvidia_rs_drm.ko"]])
        generation = int((self.root / "modeset-generation").read_text())
        self.assertEqual(generation, 2)
        self.assertEqual(json.loads((self.root / "mounted-generations.json").read_text())["nvidia-modeset"], generation)
        self.assert_helper_selection(["--bind"])
        self.assertFalse(any(call[0].endswith("caps") for call in self.calls("alias-helper")))
        self.assertTrue((self.root / "service-active").exists())

    def test_post_display_holder_rebinds_reloaded_modeset_without_touching_caps(self):
        self.assert_post_display_refusal_restores_state(holder_after_display=True)

    def test_second_service_stop_failure_rebinds_reloaded_modeset_without_touching_caps(self):
        self.assert_post_display_refusal_restores_state(service_stop_failure_at=2)

    def exercise_display_timeout(self, module):
        self.fixture({"nvidiactl", "nvidia1", "nvidia-uvm", "nvidia-modeset"},
                     modules=("nvidia_rs_drm", "nvidia_rs_modeset"),
                     delayed_rmmod=module, fast_poll=True)
        original = self.node_identity()
        stdout = self.root / "reload.stdout"
        stderr = self.root / "reload.stderr"
        arguments = [self.shell, str(self.script)]
        # File-backed output lets the parent exit while its deliberately blocked
        # child still holds stdout. A private process group bounds all cleanup.
        with stdout.open("w") as output, stderr.open("w") as errors:
            process = subprocess.Popen(arguments, cwd=self.root, env=self.environment(),
                                       stdout=output, stderr=errors, start_new_session=True)
            try:
                status = process.wait(timeout=10)
                self.result = subprocess.CompletedProcess(arguments, status, stdout.read_text(), stderr.read_text())
                self.read_events()
                self.assertNotEqual(status, 0, self.result)
                self.assertIn("has not returned after 60 s", self.result.stdout)
                worker = int((self.root / "delayed-rmmod-ready").read_text())
                os.kill(worker, 0)  # The timeout really precedes the child's return.
                self.assertFalse((self.root / "delayed-rmmod-done").exists())
                self.assertEqual((self.root / "delayed-rmmod-service").read_text(), "active")
                self.assertTrue((self.root / "service-active").exists())
                self.assertEqual(self.node_identity(), original)
                self.assertFalse(self.calls("alias-helper") + self.calls("insmod"))
                self.assertEqual(sum(call[0] == "stop" for call in self.calls("systemctl")), 1)
                # Let the real child finish before retrying. The production
                # script is unchanged; only its sleep command polls faster.
                (self.root / "release-rmmod").touch()
                self.wait_for_worker_release("rmmod")
                self.assertEqual(self.node_identity(), original)
                self.assertTrue((self.root / "service-active").exists())
            finally:
                (self.root / "release-rmmod").touch()
                try:
                    # The real supervisor gives its body a private session.
                    # Kill that known fixture group as well as the outer shim.
                    group = self.root / "body-process-group"
                    if group.exists():
                        os.killpg(int(group.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=5)
        self.config.pop("delayed_rmmod")
        (self.root / "config.json").write_text(json.dumps(self.config))
        (self.root / "commands.jsonl").unlink()
        result = self.run_reload()
        self.assert_helper_selection(["--unbind", "--bind"])
        self.assertEqual(result.returncode, 0, result)
        self.assert_snapshot_restored()
        self.assertNotIn([module], self.calls("rmmod"), "the late worker already removed this display module")
        self.assertTrue((self.root / "sys/module/nvidia_rs_drm").exists())
        self.assertTrue((self.root / "sys/module/nvidia_rs_modeset").exists())
        self.assertTrue((self.root / "service-active").exists())

    def test_drm_timeout_preserves_nodes_service_and_retry_selection(self):
        self.exercise_display_timeout("nvidia_rs_drm")

    def test_modeset_timeout_preserves_nodes_service_and_retry_selection(self):
        self.exercise_display_timeout("nvidia_rs_modeset")


if __name__ == "__main__":
    unittest.main()
