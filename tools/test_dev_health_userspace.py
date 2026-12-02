#!/usr/bin/env python3
"""Exercise dev_health command construction without GPU access or real sudo."""

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


SOURCE = Path(__file__).resolve().parent / "dev_health.sh"
BDF = "0000:01:00.0"

FIXTURE = r'''
import json
import os
from pathlib import Path
import sys

root = Path(os.environ["NV_HEALTH_FIXTURE_ROOT"])
name = Path(sys.argv[0]).name
args = sys.argv[1:]
with (root / "events.jsonl").open("a") as stream:
    stream.write(json.dumps({"name": name, "args": args, "executable": sys.argv[0],
                             "library_path": os.environ.get("LD_LIBRARY_PATH")}) + "\n")
if name in ("ps", "dmesg"):
    sys.exit(0)
if name == "sudo":
    assert args[0] == "-n", args
    # Model sudo's loader-variable scrub, even when the parent exported a value.
    environment = dict(os.environ)
    environment.pop("LD_LIBRARY_PATH", None)
    os.execvpe(args[1], args[1:], environment)
if name == "timeout":
    assert args[:2] == ["-k", "5"] and args[2] in ("15", "30"), args
    status = int(os.environ.get("NV_HEALTH_FIXTURE_TIMEOUT", "0"))
    if status:
        sys.exit(status)
    os.execvpe(args[3], args[3:], os.environ)
if name == "nvidia-smi":
    if args == ["-L"]:
        print("GPU 0: fixture (UUID: GPU-00000000-0000-0000-0000-000000000001)")
    elif args == ["-i", "0000:01:00.0", "--query-gpu=pci.bus_id,uuid", "--format=csv,noheader"]:
        print("00000000:01:00.0, GPU-00000000-0000-0000-0000-000000000001")
    else:
        sys.exit("unexpected fixture query: " + repr(args))
    sys.exit(0)
sys.exit("unexpected fixture command: " + name)
'''


class HealthUserspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="nv-health-userspace-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for directory in ("tools", "bin", "tmp", "proc/sys/kernel", "sys/module/nvidia_rs",
                          "sys/bus/pci/drivers/nvidia_rs", "paired 580 userspace"):
            (self.root / directory).mkdir(parents=True)
        source = SOURCE.read_text()
        source = re.sub(r"/(proc|sys)/", lambda match: str(self.root / match[1]) + "/", source)
        (self.root / "tools/dev_health.sh").write_text(source)
        (self.root / "proc/sys/kernel/tainted").write_text("0\n")
        (self.root / "sys/module/nvidia_rs/initstate").write_text("live\n")
        (self.root / "sys/bus/pci/drivers/nvidia_rs" / BDF).mkdir()
        for name in ("ps", "sudo", "timeout", "dmesg", "nvidia-smi"):
            self.make_executable(self.root / "bin" / name)
        self.libdir = self.root / "paired 580 userspace"
        self.make_executable(self.libdir / "nvidia-smi")
        for name in ("sh", "cat", "awk", "grep", "env", "true", "mktemp", "rm", "tail"):
            executable = shutil.which(name)
            self.assertIsNotNone(executable)
            (self.root / "bin" / name).symlink_to(executable)

    def make_executable(self, path):
        path.write_text(f"#!{sys.executable}\n" + FIXTURE)
        path.chmod(0o755)

    def run_case(self, mode, *, libdir=None, timeout_status=0, taint=0):
        (self.root / "events.jsonl").unlink(missing_ok=True)
        (self.root / "proc/sys/kernel/tainted").write_text(f"{taint}\n")
        environment = {
            "PATH": str(self.root / "bin"), "LC_ALL": "C", "PYTHONNOUSERSITE": "1",
            "TMPDIR": str(self.root / "tmp"), "NV_HEALTH_FIXTURE_ROOT": str(self.root),
            "NV_HEALTH_FIXTURE_TIMEOUT": str(timeout_status),
            "LD_LIBRARY_PATH": "unrelated outer loader override",
        }
        if libdir is not None:
            environment["NV_RS_CUDA_LIBDIR"] = str(libdir)
        result = subprocess.run(
            [str(self.root / "bin/sh"), "tools/dev_health.sh", mode,
             *([BDF] if mode == "pre-unbind" else [])],
            cwd=self.root, env=environment, capture_output=True, text=True, timeout=10,
        )
        log = self.root / "events.jsonl"
        events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return result, events

    def test_paired_queries_keep_space_path_after_sudo_scrub(self):
        for mode, seconds in (("post", "30"), ("pre-unbind", "15")):
            with self.subTest(mode=mode):
                result, events = self.run_case(mode, libdir=self.libdir.name)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                probes = [event for event in events if event["name"] == "nvidia-smi"]
                self.assertEqual(len(probes), 1, events)
                self.assertEqual(probes[0]["executable"], str(self.libdir / "nvidia-smi"))
                self.assertEqual(probes[0]["library_path"], str(self.libdir))
                expected_args = (["-L"] if mode == "post" else
                                 ["-i", BDF, "--query-gpu=pci.bus_id,uuid", "--format=csv,noheader"])
                self.assertEqual(probes[0]["args"], expected_args)
                deadline = next(event for event in events if event["name"] == "timeout")
                expected = ["-k", "5", seconds, "sudo", "-n", "env"]
                if mode == "pre-unbind":
                    expected.append("LC_ALL=C")
                expected += [f"LD_LIBRARY_PATH={self.libdir}", str(self.libdir / "nvidia-smi"), *expected_args]
                self.assertEqual(deadline["args"], expected)

    def test_empty_library_dir_keeps_original_system_commands(self):
        for mode in ("post", "pre-unbind"):
            for libdir in (None, ""):
                with self.subTest(mode=mode, libdir=libdir):
                    result, events = self.run_case(mode, libdir=libdir)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    probe = next(event for event in events if event["name"] == "nvidia-smi")
                    self.assertEqual(probe["executable"], str(self.root / "bin/nvidia-smi"))
                    self.assertIsNone(probe["library_path"])
                    deadline = next(event for event in events if event["name"] == "timeout")
                    expected = (["-k", "5", "30", "sudo", "-n", "nvidia-smi", "-L"] if mode == "post" else
                                ["-k", "5", "15", "sudo", "-n", "env", "LC_ALL=C", "nvidia-smi", "-i", BDF,
                                 "--query-gpu=pci.bus_id,uuid", "--format=csv,noheader"])
                    self.assertEqual(deadline["args"], expected)

    def test_bad_library_directory_stops_before_any_probe(self):
        empty = self.root / "empty userspace"
        empty.mkdir()
        non_executable = self.root / "non-executable userspace"
        non_executable.mkdir()
        (non_executable / "nvidia-smi").write_text("not an executable\n")
        for libdir in (self.root / "missing userspace", empty, non_executable):
            for mode in ("post", "pre-unbind"):
                with self.subTest(libdir=libdir.name, mode=mode):
                    result, events = self.run_case(mode, libdir=libdir)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("FAIL:", result.stdout)
                    self.assertFalse([event for event in events if event["name"] in ("timeout", "nvidia-smi")], events)

    def test_timeout_is_a_stop_signal_without_retry(self):
        for mode, seconds in (("post", "30"), ("pre-unbind", "15")):
            for status in (124, 137):
                with self.subTest(mode=mode, status=status):
                    result, events = self.run_case(mode, libdir=self.libdir, timeout_status=status)
                    self.assertEqual(result.returncode, 1 if mode == "post" else status, result.stdout + result.stderr)
                    self.assertIn("Do not retry", result.stdout + result.stderr)
                    deadlines = [event for event in events if event["name"] == "timeout"]
                    self.assertEqual(len(deadlines), 1, events)
                    self.assertEqual(deadlines[0]["args"][:3], ["-k", "5", seconds])
                    self.assertFalse([event for event in events if event["name"] == "nvidia-smi"], events)

    def test_pre_and_failed_safety_gates_never_query_gpu(self):
        for mode, taint, libdir in (("pre", 0, self.libdir), ("pre", 0, self.root / "missing"),
                                   ("post", 128, self.libdir), ("pre-unbind", 128, self.libdir)):
            with self.subTest(mode=mode, taint=taint, libdir=libdir.name):
                result, events = self.run_case(mode, libdir=libdir, taint=taint)
                self.assertEqual(result.returncode, 1 if taint else 0, result.stdout + result.stderr)
                self.assertFalse([event for event in events if event["name"] in ("timeout", "nvidia-smi")], events)
                self.assertNotIn("health userspace:", result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
