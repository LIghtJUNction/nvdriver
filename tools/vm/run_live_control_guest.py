#!/usr/bin/env python3
"""Run the production module's isolated control gate in QEMU without PCI passthrough."""

import gzip
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile


ROOT = Path(__file__).resolve().parents[2]
CONTROL_SCRIPTS = (
    "run_live_control.py",
    "live_control_test.py",
    "probe_original_clients.py",
    "probe_original_software_controls_replay.py",
)
EXTENSIONS = (
    "_ctypes", "_hashlib", "_json", "_posixsubprocess", "_struct",
    "binascii", "fcntl", "math", "select",
)
INIT = """#!/bin/busybox sh
set -eu
trap 'poweroff -f' EXIT
/bin/busybox --install -s /bin
export PATH=/bin:/usr/bin LD_LIBRARY_PATH=/usr/lib PYTHONDONTWRITEBYTECODE=1
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
rc=0
/usr/bin/python3 /tools/run_live_control.py || rc=$?
echo "NV_RS_LIVE_CONTROL_EXIT=$rc"
"""


def install(root, source, target):
    destination = root / target
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def install_python(root):
    executable = Path(sys.executable).resolve()
    install(root, executable, "usr/bin/python3")
    stdlib = Path(sysconfig.get_path("stdlib"))
    shutil.copytree(
        stdlib, root / "usr/lib" / stdlib.name,
        ignore=shutil.ignore_patterns("site-packages", "__pycache__", "test"),
    )
    extensions = [
        path for name in EXTENSIONS
        for path in (stdlib / "lib-dynload").glob(f"{name}.*.so")
    ]
    for binary in [executable, *extensions]:
        deps = subprocess.check_output(["ldd", binary], text=True)
        if "=> not found" in deps:
            raise RuntimeError(f"missing shared library for {binary}: {deps}")
        for soname, source in re.findall(r"^\s*(\S+) => (/\S+) \(", deps, re.M):
            install(root, source, "usr/lib/" + Path(soname).name)
    loader = Path("/lib64/ld-linux-x86-64.so.2")
    install(root, loader, loader.relative_to("/"))


def build_initramfs(scratch):
    root = scratch / "root"
    for name in ("dev", "proc", "sys", "tmp", "reports"):
        (root / name).mkdir(parents=True)
    busybox = shutil.which("busybox")
    if not busybox:
        raise RuntimeError("busybox is required")
    install(root, busybox, "bin/busybox")
    install_python(root)
    for path in ("kernel-open/nvidia_rs.ko", "target/compat32-rust-driver"):
        install(root, ROOT / path, path)
    for name in CONTROL_SCRIPTS:
        install(root, ROOT / "tools" / name, "tools/" + name)
    init = root / "init"
    init.write_text(INIT)
    init.chmod(0o755)
    files = b"".join(os.fsencode(path.relative_to(root)) + b"\0" for path in sorted(root.rglob("*")))
    archive = subprocess.check_output(
        ["cpio", "--null", "-o", "-H", "newc", "--quiet"], cwd=root, input=files,
    )
    image = scratch / "initramfs.cpio.gz"
    image.write_bytes(gzip.compress(archive, compresslevel=1, mtime=0))
    return image


def main():
    kernel = Path(os.environ.get("NV_RS_VMLINUZ") or f"/usr/lib/modules/{os.uname().release}/vmlinuz")
    if not kernel.is_file():
        kernel = Path(f"/boot/vmlinuz-{os.uname().release}")
    with tempfile.TemporaryDirectory(prefix="nvdriver-live-control-") as directory:
        image = build_initramfs(Path(directory))
        command = [
            "qemu-system-x86_64", "-machine", "q35,accel=kvm", "-cpu", "host",
            "-m", "512", "-smp", "2", "-nodefaults", "-display", "none",
            "-serial", "stdio", "-monitor", "none", "-nic", "none", "-no-reboot",
            "-kernel", str(kernel), "-initrd", str(image),
            "-append", "console=ttyS0 rdinit=/init loglevel=3 panic=-1",
        ]
        try:
            result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)
        except subprocess.TimeoutExpired as error:
            print((error.stdout or b"").decode(errors="replace"), end="")
            print("QEMU guest timed out", file=sys.stderr)
            return 1
    serial = result.stdout.decode(errors="replace")
    print(serial, end="")
    markers = re.findall(r"^NV_RS_LIVE_CONTROL_EXIT=(\d+)\r?$", serial, re.M)
    return int(result.returncode != 0 or markers != ["0"])


if __name__ == "__main__":
    sys.exit(main())
