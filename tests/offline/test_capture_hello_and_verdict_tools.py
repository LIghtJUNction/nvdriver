#!/usr/bin/env python3
"""Offline unit tests for capture_stock.sh, replay_live.sh, run_native_hello.py, and bringup_verdict.py."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def load_module(name: str, rel_path: str):
    path = ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestBringupVerdict(unittest.TestCase):
    def test_pri_error_words_cannot_confirm_register_state(self):
        mod = load_module("bringup_verdict", "tools/bringup_verdict.py")
        # The low bits of these error words happen to match the success masks.
        bar1 = {"result": "00000000", "block_1704_after_bind": "badf0000",
                "bind_status_1710": "badf1000"}
        reasons = mod.bar1_failures(True, bar1)
        self.assertTrue(any("0x1704 AFTER THE BIND" in reason for reason in reasons))
        self.assertTrue(any("BIND STATUS 0x1710" in reason for reason in reasons))
        reasons = mod.failures(8, {"sec2_stop": "bad00005"}, {}, None)
        self.assertTrue(any("SEC2 NOT CONFIRMED STOPPED" in reason for reason in reasons))

    def test_builtin_check_passes(self) -> None:
        res = subprocess.run(
            [sys.executable, str(ROOT / "tools/bringup_verdict.py"), "--check"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn("cases passed", res.stdout)

    def test_malformed_and_bus_error_values(self) -> None:
        mod = load_module("bringup_verdict", "tools/bringup_verdict.py")
        self.assertEqual(mod.outcome({"stage": None}, mod.ACR_COMPLETED), "invalid")
        self.assertEqual(mod.outcome({"stage": "-1"}, mod.ACR_COMPLETED), "invalid")
        self.assertEqual(mod.outcome({"stage": "100000000"}, mod.ACR_COMPLETED), "invalid")
        self.assertEqual(mod.outcome({"stage": "00080000"}, mod.ACR_COMPLETED), "completed")


class TestRunNativeHello(unittest.TestCase):
    def test_import_has_no_side_effects_and_helpers_handle_missing(self) -> None:
        mod = load_module("run_native_hello", "tools/run_native_hello.py")
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(mod.binding(Path(td)))
        self.assertIsNone(mod.resolve_libcuda("\tlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6\n"))
        self.assertIsNone(mod.resolve_libcuda("\tlibcuda.so.1 => not found\n"))

    def test_main_refuses_unbound_device_cleanly(self) -> None:
        mod = load_module("run_native_hello", "tools/run_native_hello.py")
        with self.assertRaises(SystemExit) as ctx:
            mod.main(["--pci", "ffff:ff:ff.0", "--expect-pci-driver", "nvidia_rs", "--label", "test"])
        self.assertIn("refusing mismatched PCI driver: None", str(ctx.exception))


class TestCaptureAndReplayScripts(unittest.TestCase):
    def capture_fixture(self, root: Path):
        script = root / "tools/ioctl_capture/capture_stock.sh"
        script.parent.mkdir(parents=True)
        source = (ROOT / "tools/ioctl_capture/capture_stock.sh").read_text()
        script.write_text(source.replace("/sys/bus/pci/devices/*", str(root / "pci") + "/*"))
        device = root / "pci/0000:01:00.0"
        device.mkdir(parents=True)
        (device / "vendor").write_text("0x10de\n")
        (device / "class").write_text("0x030000\n")
        # Valid input stops at this health sentinel, before any driver operation.
        (root / "tools/dev_health.sh").write_text("#!/bin/sh\n: > health-called\nexit 1\n")
        commands = root / "bin"
        commands.mkdir()
        for name in ("sudo", "modprobe", "modinfo", "insmod", "rmmod", "nvidia-smi", "sync", "gcc"):
            command = commands / name
            command.write_text("#!/bin/sh\nprintf '%s\\n' \"${0##*/}\" >> blocked-commands\nexit 99\n")
            command.chmod(0o755)
        env = {**os.environ, "PATH": str(commands) + os.pathsep + os.defpath}
        env.pop("NV_RS_DEV_RELOAD_BDF", None)
        env.pop("NV_RS_CAPTURE_BDF", None)
        return str(script), env

    def test_shell_syntax_clean(self) -> None:
        for script in ("tools/ioctl_capture/capture_stock.sh", "tools/ioctl_capture/replay_live.sh"):
            res = subprocess.run(["sh", "-n", str(ROOT / script)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"{script}: {res.stderr}")

    def test_capture_stock_rejects_bad_bdf_and_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script, env = self.capture_fixture(root)
            for bad_bdf in ("", "0000:01:00.0;id", "0000:01:00.8", "0000:01:00.A", "ffff:ff:ff.0"):
                res = subprocess.run(["sh", script, "swap"], env={**env, "NV_RS_CAPTURE_BDF": bad_bdf},
                                     capture_output=True, text=True)
                self.assertEqual(res.returncode, 2, f"bdf={bad_bdf!r}: {res.stdout}{res.stderr}")
                self.assertFalse((root / "health-called").exists())

            for bad_name in ("../escape", "/abs", "a/../b", "bad name", "trailing/"):
                res = subprocess.run(["sh", script, "run", bad_name, "--", "true"], env=env,
                                     capture_output=True, text=True)
                self.assertEqual(res.returncode, 2, f"name={bad_name!r}: {res.stdout}{res.stderr}")

            res_nocmd = subprocess.run(["sh", script, "run", "okname", "--"], env=env,
                                      capture_output=True, text=True)
            self.assertEqual(res_nocmd.returncode, 2, res_nocmd.stdout + res_nocmd.stderr)

            res_extra = subprocess.run(["sh", script, "restore", "extra"], env=env,
                                      capture_output=True, text=True)
            self.assertEqual(res_extra.returncode, 2, res_extra.stdout + res_extra.stderr)
            self.assertFalse((root / "blocked-commands").exists())

    def test_capture_target_override_and_fallback_precede_health(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script, env = self.capture_fixture(root)
            target = "0000:01:00.0"
            for overrides, expected, reaches_health in (
                ({"NV_RS_CAPTURE_BDF": target}, 1, True),
                ({"NV_RS_DEV_RELOAD_BDF": target, "NV_RS_CAPTURE_BDF": "invalid"}, 1, True),
                ({"NV_RS_DEV_RELOAD_BDF": "", "NV_RS_CAPTURE_BDF": target}, 2, False),
                ({"NV_RS_DEV_RELOAD_BDF": "invalid", "NV_RS_CAPTURE_BDF": target}, 2, False),
            ):
                with self.subTest(overrides=overrides):
                    (root / "health-called").unlink(missing_ok=True)
                    res = subprocess.run(["sh", script, "swap"], env={**env, **overrides},
                                         capture_output=True, text=True)
                    self.assertEqual(res.returncode, expected, res.stdout + res.stderr)
                    self.assertEqual((root / "health-called").exists(), reaches_health)
                    self.assertFalse((root / "blocked-commands").exists())

    def test_capture_stock_run_propagates_exit_code_and_creates_subdir(self) -> None:
        script = str(ROOT / "tools/ioctl_capture/capture_stock.sh")
        with tempfile.TemporaryDirectory() as td:
            # Run inside a temporary copy layout so repo captures/ stays clean.
            tmp_root = Path(td)
            (tmp_root / "tools/ioctl_capture").mkdir(parents=True)
            for name in ("capture_stock.sh", "nv_ioctl_capture.c"):
                (tmp_root / "tools/ioctl_capture" / name).write_text(
                    (ROOT / "tools/ioctl_capture" / name).read_text()
                )
            tmp_script = str(tmp_root / "tools/ioctl_capture/capture_stock.sh")
            # Existing permissive capture artifacts must be tightened before use.
            (tmp_root / "captures/sub").mkdir(parents=True)
            for suffix in ("jsonl", "stdout", "stderr", "verdict"):
                artifact = tmp_root / f"captures/sub/ok_case.{suffix}"
                artifact.write_text("old private data\n")
                artifact.chmod(0o644)
            ok = subprocess.run(
                ["sh", tmp_script, "run", "sub/ok_case", "--", "sh", "-c", "echo hi"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            self.assertTrue((tmp_root / "captures/sub/ok_case.jsonl").is_file())
            self.assertEqual((tmp_root / "captures/sub/ok_case.stdout").read_text(), "hi\n")
            self.assertEqual(
                (tmp_root / "captures/sub/ok_case.verdict").read_text(),
                "exit=0 records=0\n")
            for suffix in ("jsonl", "stdout", "stderr", "verdict"):
                mode = (tmp_root / f"captures/sub/ok_case.{suffix}").stat().st_mode & 0o777
                self.assertEqual(mode, 0o600, f"ok_case.{suffix} mode={mode:o}")

            # A refused rerun must preserve the previous capture diagnostics.
            for suffix in ("jsonl", "stdout", "stderr", "verdict"):
                artifact = tmp_root / f"captures/sub/preflight_case.{suffix}"
                artifact.write_text("previous diagnostics\n")
                artifact.chmod(0o644)
            refused = subprocess.run(
                ["sh", tmp_script, "run", "sub/preflight_case", "--", "true"],
                env={**os.environ, "CAPTURE_TIMEOUT": "0"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
            for suffix in ("jsonl", "stdout", "stderr", "verdict"):
                artifact = tmp_root / f"captures/sub/preflight_case.{suffix}"
                self.assertEqual(artifact.read_text(), "previous diagnostics\n")
                self.assertEqual(artifact.stat().st_mode & 0o777, 0o600)

            fail = subprocess.run(
                ["sh", tmp_script, "run", "sub/fail_case", "--", "sh", "-c", "exit 7"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(fail.returncode, 7, fail.stdout + fail.stderr)
            self.assertIn("exit=7", fail.stdout)
            self.assertEqual(
                (tmp_root / "captures/sub/fail_case.verdict").read_text(),
                "exit=7 records=0\n")

            # NV_CAPTURE_ALLOW_WORKLOAD_FAIL=1 permits ordinary non-zero workload exits when
            # ioctl records were captured, but keeps sudo failures, empty captures (0 records),
            # launch errors (126/127), and timeouts (124) fatal.
            allow_env = {**os.environ, "NV_CAPTURE_ALLOW_WORKLOAD_FAIL": "1"}
            allowed = subprocess.run(
                [
                    "sh",
                    tmp_script,
                    "run",
                    "sub/allowed_fail",
                    "--",
                    "sh",
                    "-c",
                    'printf "{}\\n" >> "$NV_CAPTURE_OUT"; exit 7',
                ],
                env=allow_env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(allowed.returncode, 0, allowed.stdout + allowed.stderr)
            self.assertEqual(
                (tmp_root / "captures/sub/allowed_fail.verdict").read_text(),
                "exit=7 records=1\n")

            empty_fail = subprocess.run(
                ["sh", tmp_script, "run", "sub/empty_fail", "--", "sh", "-c", "exit 7"],
                env=allow_env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(empty_fail.returncode, 7, empty_fail.stdout + empty_fail.stderr)

            sudo_fail = subprocess.run(
                ["sh", tmp_script, "run", "sub/sudo_fail", "--", "true"],
                env={**allow_env, "CAPTURE_SUDO": "false"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(sudo_fail.returncode, 1, sudo_fail.stdout + sudo_fail.stderr)

            missing = subprocess.run(
                ["sh", tmp_script, "run", "sub/missing_bin", "--", "/nonexistent/capture_bin"],
                env=allow_env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(missing.returncode, 127, missing.stdout + missing.stderr)

            timed = subprocess.run(
                ["sh", tmp_script, "run", "sub/timeout_case", "--", "sleep", "5"],
                env={**allow_env, "CAPTURE_TIMEOUT": "1"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(timed.returncode, 124, timed.stdout + timed.stderr)
            self.assertEqual(
                (tmp_root / "captures/sub/timeout_case.verdict").read_text(),
                "exit=124 records=0\n")

            for bad_timeout in ("--help", "0", "00", "000", "-5", "abc"):
                bad_to = subprocess.run(
                    ["sh", tmp_script, "run", "sub/bad_timeout", "--", "true"],
                    env={**allow_env, "CAPTURE_TIMEOUT": bad_timeout},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(bad_to.returncode, 2, f"timeout={bad_timeout!r}: {bad_to.stdout}{bad_to.stderr}")

    def test_replay_live_rejects_unknown_flags_and_missing_golden(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_root = Path(td)
            (tmp_root / "tools/ioctl_capture").mkdir(parents=True)
            script = tmp_root / "tools/ioctl_capture/replay_live.sh"
            source = (ROOT / "tools/ioctl_capture/replay_live.sh").read_text()
            script.write_text(source.replace("/sys/module/nvidia_rs", str(tmp_root / "module-not-loaded")))
            env = dict(os.environ)
            env.pop("NV_RS_REPLAY_GOLDEN", None)
            for flag in ("-h", "--help"):
                result = subprocess.run(["sh", script, flag], env=env, capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("--update", result.stdout)
                self.assertIn("baseline", result.stdout)
                self.assertEqual(result.stderr, "")
            self.assertFalse((tmp_root / "captures").exists())
            for arguments in (("--bogus",), ("--update", "extra"), ("--help", "--update"), ("--update", "-h")):
                res = subprocess.run(["sh", str(script), *arguments], env=env,
                                     capture_output=True, text=True)
                self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
                self.assertIn("usage:", res.stderr)
            for arguments in ((), ("--update",)):
                res3 = subprocess.run(
                    ["sh", str(script), *arguments], env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res3.returncode, 2, res3.stdout + res3.stderr)
                self.assertIn("missing golden capture", res3.stderr)

    def test_replay_golden_override_is_checked_before_module_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "tools/ioctl_capture/replay_live.sh"
            script.parent.mkdir(parents=True)
            source = (ROOT / "tools/ioctl_capture/replay_live.sh").read_text()
            script.write_text(source.replace("/sys/module/nvidia_rs", str(root / "module-not-loaded")))
            default = root / "captures/golden/stock-620.73.04.json"
            default.parent.mkdir(parents=True)
            default.write_text("{}\n")
            custom = root / "chosen golden.json"
            custom.write_text("{}\n")
            env = dict(os.environ)
            env.pop("NV_RS_REPLAY_GOLDEN", None)
            for override, expected in ((None, 1), ("", 1), (str(custom), 1), (custom.name, 1), ("missing.json", 2)):
                with self.subTest(override=override):
                    selected_env = env if override is None else {**env, "NV_RS_REPLAY_GOLDEN": override}
                    res = subprocess.run(["sh", str(script)], env=selected_env,
                                         capture_output=True, text=True)
                    self.assertEqual(res.returncode, expected, res.stdout + res.stderr)
                    if expected == 2:
                        self.assertIn("missing golden capture: missing.json", res.stderr)
                    else:
                        self.assertIn("nvidia_rs is not loaded", res.stdout)



    def test_replay_r580_checks_fresh_verdict_before_comparison_or_update(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tools = root / "tools"
            capture = tools / "ioctl_capture"
            capture.mkdir(parents=True)
            module = root / "module"
            params = module / "parameters"
            params.mkdir(parents=True)
            for name, value in (("ga10x_gsp", "Y"), ("rm_api", "580"), ("driver_version", "580.178.04")):
                (params / name).write_text(value + "\n")
            golden = root / "golden.json"
            golden.write_text("{}\n")
            replay = capture / "replay_live.sh"
            replay.write_text((ROOT / "tools/ioctl_capture/replay_live.sh").read_text().replace(
                "/sys/module/nvidia_rs", str(module)))
            (tools / "cuda_preflight.py").write_text(
                "def load_golden(path): return {'error': None, 'driver': 'stock 580.178.04'}\n"
                "def stock_version(driver): return '580.178.04'\n")
            (capture / "capture_stock.sh").write_text(
                "#!/bin/sh\n"
                '[ "$NV_CAPTURE_UVM_ABI" = 580 ] && [ "$NV_CAPTURE_ALLOW_WORKLOAD_FAIL" = 0 ] || exit 99\n'
                'out="captures/$2"\n'
                'case "$2" in */cuda-basic)\n'
                '  [ "$FIXTURE" != stale ] || exit 7\n'
                '  [ "$FIXTURE" != bad-verdict ] || { echo "exit=7 records=1" > "$out.verdict"; exit 0; };; esac\n'
                'echo "{}" > "$out.jsonl"\n'
                'echo "exit=0 records=1" > "$out.verdict"\n')
            (capture / "replay_diff.py").write_text(
                "import sys\n"
                "with open('calls.txt', 'a') as f: f.write(' '.join(sys.argv[1:]) + '\\n')\n")
            env = {**os.environ, "NV_RS_REPLAY_GOLDEN": str(golden), "NV_RS_CUDA_LIBDIR": "",
                   "NV_CAPTURE_ALLOW_WORKLOAD_FAIL": "1"}
            for scenario in ("ok", "stale", "bad-verdict"):
                with self.subTest(scenario=scenario):
                    log = root / "calls.txt"
                    log.unlink(missing_ok=True)
                    result = subprocess.run(["sh", replay, "--update"], env={**env, "FIXTURE": scenario},
                                            capture_output=True, text=True, timeout=10)
                    calls = log.read_text()
                    if scenario == "ok":
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        self.assertIn("update-baselines", calls)
                        self.assertIn("captures/ours-580", calls)
                    else:
                        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                        self.assertNotIn("update-baselines", calls)
                        self.assertNotIn("cuda-basic", calls)


if __name__ == "__main__":
    unittest.main()
