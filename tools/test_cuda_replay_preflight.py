#!/usr/bin/env python3
"""Run replay_live.sh against fake module parameters and capture/diff commands.

Usage: python3 tools/test_cuda_replay_preflight.py [tools/ioctl_capture/replay_live.sh]
All paths and outputs are temporary. The fixtures never run CUDA or nvidia-smi.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


SOURCE = Path(__file__).resolve().parents[1] / "tools/ioctl_capture/replay_live.sh"
CAPTURE_SOURCE = Path(__file__).resolve().parents[1] / "tools/ioctl_capture/capture_stock.sh"
DIFF_SOURCE = Path(__file__).resolve().parents[1] / "tools/ioctl_capture/replay_diff.py"
PREFLIGHT_SOURCE = Path(__file__).resolve().parents[1] / "tools/cuda_preflight.py"
DEFAULT_GOLDEN = "captures/golden/stock-620.73.04.json"
CUSTOM_GOLDEN = "captures/golden/reference 580.json"
DRIVER_580 = "stock 580.178.04 (fixture)"
DRIVER_620 = "stock 620.73.04 (fixture)"
WORKLOADS = ["nvidia-smi-L", "nvidia-smi", "cuda-basic"]
UNSET = object()


def golden_fixture(driver=DRIVER_580):
    return {"driver": driver, "workloads": {
        name: [{"kind": "ioctl", "node": "ctl", "nr": 210, "status": "ok"}]
        for name in WORKLOADS
    }}


def original_baseline(name):
    return (json.dumps([f"original {name}"], indent=2) + "\n").encode()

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
    output = (Path(os.environ["NV_CAPTURE_ROOT"]) / (args[2] + ".jsonl")).resolve()
    if not output.is_relative_to(root):
        sys.exit("capture fixture path escaped temporary root")
    record = {"dev": "/dev/nvidiactl", "request": "0x46d2", "nr": "0xd2",
              "out": "", "rc": 0, "errno": 0}
    data = json.dumps(record) + "\n"
    if output.stem == os.environ.get("NV_REPLAY_FIXTURE_BAD_CAPTURE"):
        data = os.environ["NV_REPLAY_FIXTURE_BAD_CAPTURE_DATA"]
    output.write_text(data)
    output.with_suffix(".verdict").write_text("exit=" + os.environ["NV_REPLAY_FIXTURE_CAPTURE_STATUS"] + " records=1\n")
    with (root / "events.jsonl").open("a") as stream:
        stream.write(json.dumps(["capture_env", os.environ.get("NV_CAPTURE_LIBRARY_PATH")]) + "\n")
    sys.exit(int(os.environ["NV_REPLAY_FIXTURE_CAPTURE_STATUS"]))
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
        # The lock identity check compares two descriptors in this process.
        # Keep that path real while redirecting module and device lookups.
        for name in ("sys", "dev"):
            source = source.replace(f"/{name}/", f"{self.root}/{name}/")
        # The redirected health output needs an ordinary empty file at fake /dev/null.
        (self.root / "dev").mkdir()
        (self.root / "dev/null").write_text("")
        (self.root / "tools/ioctl_capture/replay_live.sh").write_text(source)
        (self.root / "fixture.py").write_text(FIXTURE)
        # Run the real parser/comparator, recording only its command boundary.
        diff_source = DIFF_SOURCE.read_text().replace(
            'if __name__ == "__main__":\n',
            'if __name__ == "__main__":\n'
            '    with open("events.jsonl", "a") as stream:\n'
            '        stream.write(json.dumps(sys.argv[1:]) + "\\n")\n',
        )
        (self.root / "tools/ioctl_capture/replay_diff.py").write_text(diff_source)
        (self.root / "tools/cuda_preflight_impl.py").write_text(PREFLIGHT_SOURCE.read_text())
        shutil.copyfile(PREFLIGHT_SOURCE.with_name("file_digest.py"), self.root / "tools/file_digest.py")
        (self.root / "tools/cuda_preflight.py").write_text(
            'from cuda_preflight_impl import load_golden, stock_version\n'
            'if __name__ == "__main__":\n'
            '    import runpy, sys\n    sys.argv.insert(1, "preflight")\n'
            '    runpy.run_path("fixture.py", run_name="__main__")\n'
        )
        (self.root / "tools/ioctl_capture/capture_stock.sh").write_text(
            '#!/bin/sh\nexec python3 fixture.py capture "$@"\n'
        )
        (self.root / "tools/dev_health.sh").write_text(
            '#!/bin/sh\nexec python3 fixture.py health "$@"\n'
        )
        (self.root / DEFAULT_GOLDEN).write_text(json.dumps(golden_fixture(DRIVER_620)))
        (self.root / "captures/ours/cuda-basic.jsonl").write_text("original R620 capture\n")
        (self.root / "captures/baseline/cuda-basic.json").write_text('["original R620 comparison baseline"]\n')
        for name in ("sh", "dirname", "cat", "mkdir", "flock", "mktemp", "grep"):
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
        golden: object = UNSET, bad_capture: str | None = None,
        bad_capture_data: str = "not json\n",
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
            payload = golden_fixture(baseline)
            if baseline is None:
                payload.pop("driver")
            if golden is not UNSET:
                payload = golden
            custom.write_text(json.dumps(payload))
        log = self.root / "events.jsonl"
        log.unlink(missing_ok=True)
        if existing_baselines:
            directory = self.root / "captures/baseline-580"
            directory.mkdir(exist_ok=True)
            for name in WORKLOADS:
                (directory / f"{name}.json").write_bytes(original_baseline(name))
        env = {
            "PATH": str(self.root / "bin"), "LC_ALL": "C", "PYTHONNOUSERSITE": "1",
            "NV_REPLAY_FIXTURE_ROOT": str(self.root),
            "NV_REPLAY_FIXTURE_HEALTH_FAIL": str(int(health_failure)),
            "NV_REPLAY_FIXTURE_PREFLIGHT_FAIL": str(int(preflight_failure)),
            "NV_REPLAY_FIXTURE_CAPTURE_STATUS": str(capture_status),
            "LD_LIBRARY_PATH": "inherited loader override",
            "NV_REPLAY_FIXTURE_BAD_CAPTURE": bad_capture or "",
            "NV_REPLAY_FIXTURE_BAD_CAPTURE_DATA": bad_capture_data,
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

    def artifact_dir(self, result, directory):
        paths = [Path(line.removeprefix("replay artifacts: ")) for line in result.stdout.splitlines()
                 if line.startswith("replay artifacts: ")]
        self.assertEqual(len(paths), 1, result.stdout)
        run, = paths
        self.assertEqual(run.parent, self.root / "captures" / directory)
        self.assertTrue(run.name.startswith("replay."))
        self.assertEqual(run.stat().st_mode & 0o777, 0o700)
        for name in WORKLOADS:
            self.assertTrue((run / (name + ".jsonl")).is_file())
            self.assertTrue((run / (name + ".verdict")).is_file())
        return run

    def assert_r620_preserved(self) -> None:
        self.assertEqual((self.root / "captures/ours/cuda-basic.jsonl").read_text(), "original R620 capture\n")
        self.assertEqual((self.root / "captures/baseline/cuda-basic.json").read_text(), '["original R620 comparison baseline"]\n')
        self.assertEqual(json.loads((self.root / DEFAULT_GOLDEN).read_text())["driver"], DRIVER_620)

    def assert_no_capture(self, events: list[list[str]]) -> None:
        self.assertFalse([event for event in events if event[0] in {"capture", "diff", "update-baselines"}], events)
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
        self.assertEqual([event[2] for event in captures], WORKLOADS)
        run = self.artifact_dir(result, "ours-580")
        if update:
            self.assertEqual(diffs, [])
            self.assertEqual([event for event in events if event[0] == "update-baselines"], [
                ["update-baselines", CUSTOM_GOLDEN, str(run), "captures/baseline-580"]
            ])
            for name in WORKLOADS:
                self.assertEqual(json.loads((self.root / f"captures/baseline-580/{name}.json").read_text()), [])
        else:
            self.assertEqual(len(diffs), 3)
            for event, name in zip(diffs, WORKLOADS):
                self.assertEqual(event, [
                    "diff", CUSTOM_GOLDEN, name, str(run / (name + ".jsonl")),
                    *(["--baseline", f"captures/baseline-580/{name}.json"] if existing else []),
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
                self.assertIn("driver metadata", result.stderr)
                self.assertEqual(events, [])
                self.assert_no_capture(events)

    def test_missing_or_malformed_baseline_refused(self) -> None:
        for mode in ({}, {"ga10x": "N", "update": True}):
            for field, message in (("missing", "missing golden capture"), ("malformed", "cannot read baseline")):
                with self.subTest(mode=mode, field=field):
                    result, events = self.run_case(**mode, **{field: True})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(message, result.stderr)
                    self.assertEqual(events, [])
                    self.assert_no_capture(events)

    def test_r580_updates_only_its_own_comparison_baselines(self) -> None:
        result, events = self.run_case(ga10x="1", version="580.178.04", update=True)
        self.assert_r580_run(result, events, update=True)

    def test_empty_version_defaults_to_r580_even_with_gsp_abi_620(self) -> None:
        result, events = self.run_case()
        self.assert_r580_run(result, events, update=False)
        self.assertFalse((self.root / "captures/baseline-580").exists())
        self.assertIn(["preflight_env", ""], events)

    def test_null_charp_version_uses_r580_default(self) -> None:
        result, events = self.run_case(version="(null)")
        self.assert_r580_run(result, events, update=False)

    def test_existing_r580_baselines_are_used_without_update(self) -> None:
        result, events = self.run_case(existing_baselines=True)
        self.assert_r580_run(result, events, update=False, existing=True)
        for name in WORKLOADS:
            self.assertEqual((self.root / f"captures/baseline-580/{name}.json").read_bytes(), original_baseline(name))

    def test_other_runtime_keeps_r620_default(self) -> None:
        result, events = self.run_case(ga10x="N", rm_api="620", explicit=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        captures = [event for event in events if event[0] == "capture"]
        diffs = [event for event in events if event[0] == "diff"]
        self.assertEqual([event[2] for event in captures], WORKLOADS)
        run = self.artifact_dir(result, "ours")
        self.assertEqual(len(diffs), 3)
        for event, name in zip(diffs, WORKLOADS):
            self.assertEqual(event, [
                "diff", DEFAULT_GOLDEN, name, str(run / (name + ".jsonl")),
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


    def test_incomplete_or_uncomparable_golden_blocks_both_runtime_paths(self) -> None:
        invalid = [None, [], {"driver": DRIVER_580}, {"driver": DRIVER_580, "workloads": []}]
        for name in WORKLOADS:
            missing = golden_fixture()
            del missing["workloads"][name]
            invalid.append(missing)
            for steps in ([], {}, "not steps", [None], [17], [{}],
                          [{"kind": "ioctl"}], [{"kind": [], "status": "ok"}],
                          [{"kind": "unknown", "status": 0}],
                          [{"kind": "free", "status": None}],
                          [{"kind": "control", "cmd": "1", "size": 4, "status": 0}],
                          [{"kind": "alloc", "class": 1, "size": True, "status": 0}],
                          [{"kind": "ioctl", "node": "ctl", "nr": 1, "status": []}]):
                data = golden_fixture()
                data["workloads"][name] = steps
                invalid.append(data)
        for ga10x in ("Y", "N"):
            for data in invalid:
                with self.subTest(ga10x=ga10x, data=data):
                    result, events = self.run_case(ga10x=ga10x, golden=data, update=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("cannot read baseline", result.stderr)
                    self.assertEqual(events, [])
                    self.assert_no_capture(events)

    def test_later_real_parser_failure_preserves_all_old_baseline_bytes(self) -> None:
        for workload in WORKLOADS[1:]:
            # Exercise JSON decoding and step_of(), rather than a mocked diff exit.
            for capture in ("not json\n", '{"out":"not-hex"}\n', '{"out":""}\n', "\n\n"):
                with self.subTest(workload=workload, capture=capture):
                    result, events = self.run_case(update=True, existing_baselines=True,
                                                   bad_capture=workload, bad_capture_data=capture)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("cannot update replay baselines", result.stderr)
                    self.assertIn("nvidia-smi-L: stock", result.stdout)
                    self.assertNotIn("baseline written", result.stdout)
                    self.assertEqual(len([event for event in events if event[0] == "capture"]), 3)
                    for name in WORKLOADS:
                        self.assertEqual((self.root / f"captures/baseline-580/{name}.json").read_bytes(), original_baseline(name))
                    self.assertEqual(list((self.root / "captures").glob(".replay-baselines-*")), [])
                    self.assert_r620_preserved()

    def test_later_parser_failure_does_not_create_a_partial_baseline_set(self) -> None:
        for workload in WORKLOADS[1:]:
            with self.subTest(workload=workload):
                result, _ = self.run_case(update=True, bad_capture=workload)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("cannot update replay baselines", result.stderr)
                self.assertFalse((self.root / "captures/baseline-580").exists())
                self.assertEqual(list((self.root / "captures").glob(".replay-baselines-*")), [])
                self.assert_r620_preserved()

    def test_success_replaces_all_three_existing_baselines(self) -> None:
        result, events = self.run_case(update=True, existing_baselines=True)
        self.assert_r580_run(result, events, update=True)
        for name in WORKLOADS:
            self.assertNotEqual((self.root / f"captures/baseline-580/{name}.json").read_bytes(), original_baseline(name))
        self.assertEqual(list((self.root / "captures").glob(".replay-baselines-*")), [])

    def test_failed_capture_never_publishes_baselines(self) -> None:
        result, events = self.run_case(update=True, existing_baselines=True, capture_status=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse([event for event in events if event[0] == "update-baselines"])
        for name in WORKLOADS:
            self.assertEqual((self.root / f"captures/baseline-580/{name}.json").read_bytes(), original_baseline(name))

    def test_legacy_update_also_compares_all_workloads_before_publish(self) -> None:
        before = (self.root / "captures/baseline/cuda-basic.json").read_bytes()
        result, _ = self.run_case(ga10x="N", explicit=False, update=True, bad_capture="nvidia-smi")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.root / "captures/baseline/cuda-basic.json").read_bytes(), before)
        self.assertFalse((self.root / "captures/baseline/nvidia-smi-L.json").exists())
        self.assertFalse((self.root / "captures/baseline/nvidia-smi.json").exists())
        result, events = self.run_case(ga10x="N", explicit=False, update=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([event for event in events if event[0] == "update-baselines"], [
            ["update-baselines", DEFAULT_GOLDEN, str(self.artifact_dir(result, "ours")), "captures/baseline"]
        ])
        for name in WORKLOADS:
            self.assertEqual(json.loads((self.root / f"captures/baseline/{name}.json").read_text()), [])


class BaselinePublicationTests(unittest.TestCase):
    def setUp(self) -> None:
        spec = importlib.util.spec_from_file_location("replay_diff_publication", DIFF_SOURCE)
        self.diff = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.diff)

    def test_replace_failure_restores_existing_or_absent_baselines(self) -> None:
        for existing in (False, True):
            for fail_call in (2, 3):
                with self.subTest(existing=existing, fail_call=fail_call), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    target = root / "baseline"
                    if existing:
                        target.mkdir()
                        for name in WORKLOADS:
                            (target / (name + ".json")).write_bytes(original_baseline(name))
                    prepared = {name: [f"new {name}"] for name in WORKLOADS}
                    replace = self.diff.os.replace
                    calls = 0

                    def inject(source, destination):
                        nonlocal calls
                        calls += 1
                        if calls == fail_call:
                            raise OSError("injected publication failure")
                        return replace(source, destination)

                    with mock.patch.object(self.diff.os, "replace", side_effect=inject):
                        with self.assertRaisesRegex(OSError, "injected publication failure"):
                            self.diff.publish_baselines(target, prepared)
                    if existing:
                        for name in WORKLOADS:
                            self.assertEqual((target / (name + ".json")).read_bytes(), original_baseline(name))
                    else:
                        self.assertFalse(target.exists())
                    self.assertEqual(list(root.glob(".replay-baselines-*")), [])

    def test_failed_rollback_reports_and_retains_recovery_copies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "baseline"
            target.mkdir()
            for name in WORKLOADS:
                (target / (name + ".json")).write_bytes(original_baseline(name))
            replace = self.diff.os.replace
            calls = 0

            def inject(source, destination):
                nonlocal calls
                calls += 1
                if calls in (2, 3):
                    raise OSError("injected publication or rollback failure")
                return replace(source, destination)

            with mock.patch.object(self.diff.os, "replace", side_effect=inject):
                with self.assertRaisesRegex(OSError, "recovery copies retained"):
                    self.diff.publish_baselines(target, {name: [] for name in WORKLOADS})
            saved = list(root.glob(".replay-baselines-*"))
            self.assertEqual(len(saved), 1)
            self.assertEqual((saved[0] / "old/nvidia-smi-L.json").read_bytes(), original_baseline("nvidia-smi-L"))
            for name in WORKLOADS[1:]:
                self.assertEqual((target / (name + ".json")).read_bytes(), original_baseline(name))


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
    assert args[:3] == ["-k", "5", "--"]
    os.environ.pop("LD_PRELOAD", None)
    os.execvp(args[4], args[4:])
if action == "workload":
    Path(os.environ["NV_CAPTURE_OUT"]).write_text('{"fixture":true}\n')
    sys.exit(0)
sys.exit("unexpected capture fixture stage: " + action)
'''


class CaptureLoaderEnvironmentTests(unittest.TestCase):
    def run_capture(self, library_path: str | None, use_sudo: bool = True, *,
                    capture_timeout: str | None = None, expected_returncode: int = 0):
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
            for name in ("sh", "bash", "dirname", "mkdir", "cat", "wc", "env", "mktemp", "chmod", "rm", "grep", "tr"):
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
            if capture_timeout is not None:
                env["CAPTURE_TIMEOUT"] = capture_timeout
            result = subprocess.run(
                [str(root / "bin/sh"), "tools/ioctl_capture/capture_stock.sh", "run", "fixture", "--",
                 "python3", str(fixture), "workload", "argument with spaces"],
                cwd=root, env=env, text=True, capture_output=True, timeout=10, check=False,
            )
            log = root / "events.jsonl"
            events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            self.assertEqual(result.returncode, expected_returncode, result.stdout + result.stderr)
            if expected_returncode == 0:
                self.assertEqual(next(event for event in events if event["stage"] == "workload")["args"], ["argument with spaces"])
            else:
                self.assertIn("invalid CAPTURE_TIMEOUT=", result.stderr)
            return events

    def test_all_zero_timeouts_are_rejected_before_launch(self):
        for value in ("0", "00", "000"):
            with self.subTest(capture_timeout=value):
                events = self.run_capture(None, capture_timeout=value, expected_returncode=2)
                self.assertFalse({"timeout", "workload"} & {event["stage"] for event in events})

    def test_non_decimal_timeouts_are_rejected_before_launch(self):
        for value in ("1s", "1.5", "-1", " 1"):
            with self.subTest(capture_timeout=value):
                events = self.run_capture(None, capture_timeout=value, expected_returncode=2)
                self.assertFalse({"timeout", "workload"} & {event["stage"] for event in events})

    def test_positive_decimal_timeouts_are_preserved(self):
        for value in ("01", "08", "30"):
            with self.subTest(capture_timeout=value):
                events = self.run_capture(None, capture_timeout=value)
                timeout = next(event for event in events if event["stage"] == "timeout")
                self.assertEqual(timeout["args"][:4], ["-k", "5", "--", value])

    def test_unset_and_empty_timeouts_use_default(self):
        for value in (None, ""):
            with self.subTest(capture_timeout=value):
                events = self.run_capture(None, capture_timeout=value)
                timeout = next(event for event in events if event["stage"] == "timeout")
                self.assertEqual(timeout["args"][:4], ["-k", "5", "--", "30"])

    def test_explicit_library_path_survives_sudo_environment_cleanup(self):
        directory = "/isolated 580 userspace/lib"
        events = self.run_capture(directory)
        self.assertEqual(next(event for event in events if event["stage"] == "sudo")["library_path"], "/inherited loader override")
        self.assertIsNone(next(event for event in events if event["stage"] == "timeout")["library_path"])
        self.assertEqual(next(event for event in events if event["stage"] == "workload")["library_path"], directory)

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
