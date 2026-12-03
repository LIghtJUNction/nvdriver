#!/usr/bin/env python3
"""Run replay_live.sh against fake module parameters and capture/diff commands.

Usage: python3 tools/test_cuda_replay_preflight.py [tools/ioctl_capture/replay_live.sh]
All paths and outputs are temporary. The fixtures never run CUDA or nvidia-smi.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "tools/ioctl_capture/replay_live.sh"
CAPTURE_SOURCE = Path(__file__).resolve().parents[1] / "tools/ioctl_capture/capture_stock.sh"
DEFAULT_GOLDEN = "captures/golden/stock-620.73.04.json"
CUSTOM_GOLDEN = "captures/golden/reference 580.json"
DRIVER_580 = "stock 580.178.04 (fixture)"
DRIVER_620 = "stock 620.73.04 (fixture)"
WORKLOADS = ["nvidia-smi-L", "nvidia-smi", "cuda-basic"]

FIXTURE = r'''
import json
import os
from pathlib import Path
import sys

root = Path(os.environ["NV_REPLAY_FIXTURE_ROOT"]).resolve()
args = sys.argv[1:]
with (root / "events.jsonl").open("a") as stream:
    stream.write(json.dumps(args) + "\n")
if args[:1] == ["preflight"]:
    with (root / "events.jsonl").open("a") as stream:
        stream.write(json.dumps(["preflight_env", os.environ.get("LD_LIBRARY_PATH")]) + "\n")
    sys.exit(int(os.environ["NV_REPLAY_FIXTURE_PREFLIGHT_FAIL"]))
if args == ["health", "pre"]:
    sys.exit(int(os.environ["NV_REPLAY_FIXTURE_HEALTH_FAIL"]))
if args[:2] == ["capture", "run"] and args[3:4] == ["--"]:
    output = (root / "captures" / (args[2] + ".jsonl")).resolve()
    if not output.is_relative_to(root):
        sys.exit("capture fixture path escaped temporary root")
    output.write_text('{"fixture":true}\n')
    with (root / "events.jsonl").open("a") as stream:
        stream.write(json.dumps(["capture_env", os.environ.get("NV_CAPTURE_LIBRARY_PATH")]) + "\n")
    sys.exit(int(os.environ["NV_REPLAY_FIXTURE_CAPTURE_STATUS"]))
if args[:1] == ["diff"]:
    sys.exit(0)
sys.exit("unexpected fixture invocation: " + repr(args))
'''


class ReplayPreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="nv-replay-preflight-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.assertRegex(str(self.root), r"^[A-Za-z0-9_./-]+$")
        for name in (
            "tools/ioctl_capture", "bin", "sys/module/nvidia_rs/parameters",
            "captures/golden", "captures/ours", "captures/baseline",
        ):
            (self.root / name).mkdir(parents=True)
        self.params = self.root / "sys/module/nvidia_rs/parameters"
        source = SOURCE.read_text()
        commands = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
        self.assertIsNone(re.search(r"/(?:usr/)?s?bin/", commands), "absolute executable needs a fixture")
        for name in ("sys", "proc", "dev"):
            source = source.replace(f"/{name}/", f"{self.root}/{name}/")
        # The redirected health output needs an ordinary empty file at fake /dev/null.
        (self.root / "dev").mkdir()
        (self.root / "dev/null").write_text("")
        (self.root / "tools/ioctl_capture/replay_live.sh").write_text(source)
        (self.root / "tools/ioctl_capture/replay_diff.py").write_text(FIXTURE)
        (self.root / "tools/cuda_preflight.py").write_text(
            'import runpy, sys\nsys.argv.insert(1, "preflight")\n'
            'runpy.run_path("tools/ioctl_capture/replay_diff.py", run_name="__main__")\n'
        )
        (self.root / "tools/ioctl_capture/capture_stock.sh").write_text(
            '#!/bin/sh\nexec python3 tools/ioctl_capture/replay_diff.py capture "$@"\n'
        )
        (self.root / "tools/dev_health.sh").write_text(
            '#!/bin/sh\nexec python3 tools/ioctl_capture/replay_diff.py health "$@"\n'
        )
        (self.root / DEFAULT_GOLDEN).write_text(json.dumps({"driver": DRIVER_620, "workloads": {}}))
        (self.root / "captures/ours/cuda-basic.jsonl").write_text("original R620 capture\n")
        (self.root / "captures/baseline/cuda-basic.json").write_text("original R620 comparison baseline\n")
        for name in ("sh", "dirname", "cat", "mkdir"):
            command = shutil.which(name)
            if command is None:
                self.fail(f"required utility unavailable: {name}")
            (self.root / "bin" / name).symlink_to(command)
        (self.root / "bin/python3").symlink_to(sys.executable)

    def run_case(
        self, *, ga10x: str = "Y", rm_api: str = "580", version: str = "",
        explicit: bool = True, baseline: object = DRIVER_580, update: bool = False,
        health_failure: bool = False, missing: bool = False, malformed: bool = False,
        existing_baselines: bool = False, preflight_failure: bool = False,
        libdir: bool = False, paired_smi: bool = True, module: str | None = None,
        capture_status: int = 0, arguments: tuple[str, ...] | None = None,
        module_present: bool = True,
    ) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
        self.params.mkdir(parents=True, exist_ok=True)
        for name, value in {
            "ga10x_gsp": ga10x, "rm_api": rm_api,
            "driver_version": version, "gsp_abi": "620",
        }.items():
            (self.params / name).write_text(value + "\n")
        if not module_present:
            shutil.rmtree(self.root / "sys/module/nvidia_rs")
        custom = self.root / CUSTOM_GOLDEN
        if missing:
            custom.unlink(missing_ok=True)
        elif malformed:
            custom.write_text("not json\n")
        else:
            payload = {"workloads": {}}
            if baseline is not None:
                payload["driver"] = baseline
            custom.write_text(json.dumps(payload))
        log = self.root / "events.jsonl"
        log.unlink(missing_ok=True)
        if existing_baselines:
            directory = self.root / "captures/baseline-580"
            directory.mkdir()
            for name in WORKLOADS:
                (directory / f"{name}.json").write_text("[]\n")
        env = {
            "PATH": str(self.root / "bin"), "LC_ALL": "C", "PYTHONNOUSERSITE": "1",
            "NV_REPLAY_FIXTURE_ROOT": str(self.root),
            "NV_REPLAY_FIXTURE_HEALTH_FAIL": str(int(health_failure)),
            "NV_REPLAY_FIXTURE_PREFLIGHT_FAIL": str(int(preflight_failure)),
            "NV_REPLAY_FIXTURE_CAPTURE_STATUS": str(capture_status),
            "LD_LIBRARY_PATH": "inherited loader override",
        }
        if explicit:
            env["NV_RS_REPLAY_GOLDEN"] = CUSTOM_GOLDEN
        if module is not None:
            env["NV_RS_REPLAY_MODULE"] = module
        if libdir:
            userspace = self.root / "paired 580 userspace"
            userspace.mkdir(exist_ok=True)
            if paired_smi:
                smi = userspace / "nvidia-smi"
                smi.write_text("#!/bin/sh\nexit 99\n")
                smi.chmod(0o755)
            env["NV_RS_CUDA_LIBDIR"] = str(userspace)
        result = subprocess.run(
            [str(self.root / "bin/sh"), "tools/ioctl_capture/replay_live.sh",
             *(arguments if arguments is not None else (["--update"] if update else []))],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=10, check=False,
        )
        events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return result, events

    def assert_r620_preserved(self) -> None:
        self.assertEqual((self.root / "captures/ours/cuda-basic.jsonl").read_text(), "original R620 capture\n")
        self.assertEqual((self.root / "captures/baseline/cuda-basic.json").read_text(), "original R620 comparison baseline\n")
        self.assertEqual(json.loads((self.root / DEFAULT_GOLDEN).read_text())["driver"], DRIVER_620)

    def assert_no_capture(self, events: list[list[str]]) -> None:
        self.assertFalse([event for event in events if event[0] in {"capture", "diff"}], events)
        self.assertFalse((self.root / "captures/ours-580").exists())
        self.assertFalse((self.root / "captures/baseline-580").exists())
        self.assert_r620_preserved()

    def assert_r580_run(self, result: subprocess.CompletedProcess[str], events: list[list[str]], update: bool, existing: bool = False) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        captures = [event for event in events if event[0] == "capture"]
        diffs = [event for event in events if event[0] == "diff"]
        preflight = [event for event in events if event[0] == "preflight"]
        self.assertEqual(len(preflight), 1)
        self.assertLess(events.index(preflight[0]), events.index(["health", "pre"]))
        self.assertLess(events.index(["health", "pre"]), events.index(captures[0]))
        self.assertEqual([event[2] for event in captures], [f"ours-580/{name}" for name in WORKLOADS])
        self.assertEqual(len(diffs), 3)
        for event, name in zip(diffs, WORKLOADS):
            self.assertEqual(event, [
                "diff", CUSTOM_GOLDEN, name, f"captures/ours-580/{name}.jsonl",
                *(["--baseline", f"captures/baseline-580/{name}.json"] if update or existing else []),
                *(["--update-baseline"] if update else []),
            ])
        self.assertIn(CUSTOM_GOLDEN, result.stdout)
        self.assertIn("driver metadata", result.stdout)
        self.assert_r620_preserved()

    def test_incompatible_clients_refused_before_health(self) -> None:
        for ga10x, rm_api, version in [("Y", "620", ""), ("1", "620", "580.178.04"), ("Y", "580", "620.73.04")]:
            with self.subTest(ga10x=ga10x, rm_api=rm_api, version=version):
                result, events = self.run_case(ga10x=ga10x, rm_api=rm_api, version=version)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("requires rm_api=580", result.stderr)
                self.assertEqual(events, [])
                self.assert_no_capture(events)

    def test_help_succeeds_without_module_or_observation_events(self) -> None:
        for option in ("--help", "-h"):
            with self.subTest(option=option):
                result, events = self.run_case(arguments=(option,), module_present=False)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("usage: replay_live.sh", result.stdout)
                self.assertEqual(events, [])
                self.assert_no_capture(events)

    def test_misspelled_option_is_rejected_before_module_lookup(self) -> None:
        result, events = self.run_case(arguments=("--udpate",), module_present=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("unrecognized argument: --udpate", result.stderr)
        self.assertEqual(events, [])
        self.assert_no_capture(events)

    def test_multiple_options_are_rejected_before_module_lookup(self) -> None:
        result, events = self.run_case(arguments=("--update", "--help"), module_present=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("expected no arguments or one supported option", result.stderr)
        self.assertEqual(events, [])
        self.assert_no_capture(events)

    def test_unified_requires_explicit_r580_baseline(self) -> None:
        result, events = self.run_case(explicit=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("needs an explicit stock 580 baseline", result.stderr)
        self.assertEqual(events, [])
        self.assert_no_capture(events)

    def test_driver_metadata_is_required_not_the_filename(self) -> None:
        for driver in [DRIVER_620, None, 580, "unknown", "580.178.04", "stock 580.196.07", "stock 580.178.040"]:
            with self.subTest(driver=driver):
                result, events = self.run_case(baseline=driver)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("baseline driver metadata", result.stderr)
                self.assertEqual(events, [])
                self.assert_no_capture(events)

    def test_missing_or_malformed_baseline_refused(self) -> None:
        for options in [{"missing": True}, {"malformed": True}]:
            with self.subTest(**options):
                result, events = self.run_case(**options)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("cannot read baseline", result.stderr)
                self.assertEqual(events, [])
                self.assert_no_capture(events)

    def test_r580_updates_only_its_own_comparison_baselines(self) -> None:
        result, events = self.run_case(ga10x="1", version="580.178.04", update=True)
        self.assert_r580_run(result, events, update=True)

    def test_empty_version_defaults_to_r580_even_with_gsp_abi_620(self) -> None:
        result, events = self.run_case()
        self.assert_r580_run(result, events, update=False)
        self.assertEqual(list((self.root / "captures/baseline-580").iterdir()), [])
        self.assertIn(["preflight_env", ""], events)

    def test_null_charp_version_uses_r580_default(self) -> None:
        result, events = self.run_case(version="(null)")
        self.assert_r580_run(result, events, update=False)

    def test_existing_r580_baselines_are_used_without_update(self) -> None:
        result, events = self.run_case(existing_baselines=True)
        self.assert_r580_run(result, events, update=False, existing=True)
        for name in WORKLOADS:
            self.assertEqual((self.root / f"captures/baseline-580/{name}.json").read_text(), "[]\n")

    def test_other_runtime_keeps_r620_default(self) -> None:
        result, events = self.run_case(ga10x="N", rm_api="620", explicit=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        captures = [event for event in events if event[0] == "capture"]
        diffs = [event for event in events if event[0] == "diff"]
        self.assertEqual([event[2] for event in captures], [f"ours/{name}" for name in WORKLOADS])
        self.assertEqual(len(diffs), 3)
        for event, name in zip(diffs, WORKLOADS):
            self.assertEqual(event, [
                "diff", DEFAULT_GOLDEN, name, f"captures/ours/{name}.jsonl",
                *(["--baseline", f"captures/baseline/{name}.json"] if name == "cuda-basic" else []),
            ])
        self.assertFalse((self.root / "captures/ours-580").exists())
        self.assertFalse([event for event in events if event[0] == "preflight"])

    def test_failed_health_still_blocks_compatible_replay(self) -> None:
        result, events = self.run_case(health_failure=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dev_health pre failed", result.stdout)
        self.assertEqual([event for event in events if event[0] == "health"], [["health", "pre"]])
        self.assert_no_capture(events)

    def test_failed_metadata_preflight_stops_before_health_or_capture(self) -> None:
        result, events = self.run_case(preflight_failure=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([event[0] for event in events], ["preflight", "preflight_env"])
        self.assert_no_capture(events)

    def test_paired_userspace_and_module_paths_preserve_spaces(self) -> None:
        module = "kernel-open/candidate module.ko"
        result, events = self.run_case(libdir=True, module=module)
        self.assert_r580_run(result, events, update=False)
        directory = str(self.root / "paired 580 userspace")
        preflight = next(event for event in events if event[0] == "preflight")
        self.assertEqual(preflight, ["preflight", "--module", module, "--golden", CUSTOM_GOLDEN, "--libdir", directory])
        captures = [event for event in events if event[0] == "capture"]
        self.assertEqual(captures[0][4:], [directory + "/nvidia-smi", "-L"])
        self.assertEqual(captures[1][4:], [directory + "/nvidia-smi"])
        self.assertEqual([event for event in events if event[0] == "capture_env"], [["capture_env", directory]] * 3)
        self.assertIn("replay userspace:", result.stdout)

    def test_isolated_libraries_without_paired_smi_stop_before_capture(self) -> None:
        result, events = self.run_case(libdir=True, paired_smi=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("needs its paired executable", result.stderr)
        self.assert_no_capture(events)

    def test_first_timeout_stops_remaining_workloads(self) -> None:
        result, events = self.run_case(capture_status=124)
        self.assertEqual(result.returncode, 124)
        self.assertEqual(len([event for event in events if event[0] == "capture"]), 1)
        self.assertFalse([event for event in events if event[0] == "diff"])
        self.assert_r620_preserved()


CAPTURE_FIXTURE = r'''
import json
import os
from pathlib import Path
import sys

root = Path(os.environ["NV_CAPTURE_FIXTURE_ROOT"])
action = Path(sys.argv[0]).name
args = sys.argv[1:]
if action == "fixture.py":
    action = args.pop(0)
with (root / "events.jsonl").open("a") as stream:
    stream.write(json.dumps({"stage": action, "args": args, "library_path": os.environ.get("LD_LIBRARY_PATH")}) + "\n")
if action == "gcc":
    Path(args[args.index("-o") + 1]).write_bytes(b"not a loadable library; capture fixture only")
    sys.exit(0)
if action == "sudo":
    assert args.pop(0) == "-n"
    if args == ["true"]:
        sys.exit(0)
    os.environ.pop("LD_LIBRARY_PATH", None)
    os.execvp(args[0], args)
if action == "timeout":
    assert args[:4] == ["-k", "5", "--", "30"]
    os.environ.pop("LD_PRELOAD", None)
    os.execvp(args[4], args[4:])
if action == "workload":
    Path(os.environ["NV_CAPTURE_OUT"]).write_text('{"fixture":true}\n')
    sys.exit(0)
sys.exit("unexpected capture fixture stage: " + action)
'''


class CaptureLoaderEnvironmentTests(unittest.TestCase):
    def run_capture(self, library_path: str | None, use_sudo: bool = True):
        with tempfile.TemporaryDirectory(prefix="nv-capture-loader-") as tmp:
            root = Path(tmp)
            (root / "tools/ioctl_capture").mkdir(parents=True)
            (root / "bin").mkdir()
            source = CAPTURE_SOURCE.read_text().replace("/sys/", str(root / "sys") + "/")
            (root / "tools/ioctl_capture/capture_stock.sh").write_text(source)
            fixture = root / "fixture.py"
            fixture.write_text(CAPTURE_FIXTURE)
            for name in ("gcc", "sudo", "timeout"):
                path = root / "bin" / name
                path.write_text(f"#!{sys.executable}\n" + CAPTURE_FIXTURE)
                path.chmod(0o755)
            for name in ("sh", "dirname", "mkdir", "cat", "wc", "env"):
                command = shutil.which(name)
                self.assertIsNotNone(command, f"required utility unavailable: {name}")
                (root / "bin" / name).symlink_to(command)
            (root / "bin/python3").symlink_to(sys.executable)
            env = {"PATH": str(root / "bin"), "LC_ALL": "C", "PYTHONNOUSERSITE": "1",
                   "NV_CAPTURE_FIXTURE_ROOT": str(root), "NV_CAPTURE_UVM_ABI": "580",
                   "LD_LIBRARY_PATH": "/inherited loader override"}
            if use_sudo:
                env["CAPTURE_SUDO"] = "sudo -n"
            if library_path is not None:
                env["NV_CAPTURE_LIBRARY_PATH"] = library_path
            result = subprocess.run(
                [str(root / "bin/sh"), "tools/ioctl_capture/capture_stock.sh", "run", "fixture", "--",
                 "python3", str(fixture), "workload", "argument with spaces"],
                cwd=root, env=env, text=True, capture_output=True, timeout=10, check=False,
            )
            log = root / "events.jsonl"
            events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(next(event for event in events if event["stage"] == "workload")["args"], ["argument with spaces"])
            return events

    def test_explicit_library_path_survives_sudo_environment_cleanup(self):
        directory = "/isolated 580 userspace/lib"
        events = self.run_capture(directory)
        self.assertEqual(next(event for event in events if event["stage"] == "sudo")["library_path"], "/inherited loader override")
        for stage in ("timeout", "workload"):
            self.assertEqual(next(event for event in events if event["stage"] == stage)["library_path"], directory)

    def test_no_override_preserves_sudo_default_behavior(self):
        events = self.run_capture(None)
        self.assertIsNone(next(event for event in events if event["stage"] == "workload")["library_path"])

    def test_no_override_preserves_non_sudo_inheritance(self):
        events = self.run_capture(None, use_sudo=False)
        self.assertEqual(next(event for event in events if event["stage"] == "workload")["library_path"], "/inherited loader override")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("script", nargs="?", type=Path, default=SOURCE)
    args = parser.parse_args()
    SOURCE = args.script.resolve()
    if not SOURCE.is_file():
        parser.error(f"production script not found: {SOURCE}")
    unittest.main(argv=[sys.argv[0]], verbosity=2)
