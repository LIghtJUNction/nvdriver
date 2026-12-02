#!/usr/bin/env python3
"""Check profile changes and script delegation using a temporary installation."""

import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).with_name("nvdriverctl")


class ProfileTests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(work) / "99-nvdriverctl.conf"
        self.cli = runpy.run_path(str(SOURCE))["set_profile"].__globals__
        self.extra = "options nvidia-rs pci_target=\"\" runtime_engines=0\n"
        self.enterContext(patch.dict(self.cli, CONFIG=self.path, configured_options=self.options))

    def options(self):
        config = self.extra
        if self.path.exists():
            config += self.path.read_text()
        return list(self.cli["module_options"](config))

    def test_switch_replaces_only_managed_profile(self):
        for profile, abi in (("r580", "580"), ("r620", "620"), ("r580", "580")):
            self.cli["write_profile"](profile)
            self.assertIn(f"rm_api={abi}", self.path.read_text())
            self.assertEqual(len(self.options()), 4)
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o644)

    def test_conflict_preserves_previous_profile(self):
        self.cli["write_profile"]("r580")
        original = self.path.read_text()
        self.extra += "options nvidia_rs rm-api=580\n"
        with self.assertRaisesRegex(ValueError, "rm_api=580"):
            self.cli["write_profile"]("r620")
        self.assertEqual(self.path.read_text(), original)

    def test_existing_manual_config_and_symlink_are_preserved(self):
        manual = "options nvidia_rs runtime_engines=0\n"
        self.path.write_text(manual)
        with self.assertRaisesRegex(ValueError, "outside nvdriverctl"):
            self.cli["write_profile"]("r580")
        self.assertEqual(self.path.read_text(), manual)
        target = self.path.rename(self.path.with_name("manual.conf"))
        self.path.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            self.cli["write_profile"]("r580")
        self.assertEqual(target.read_text(), manual)

    def test_modprobe_output_handles_comments_and_unrelated_modules(self):
        config = '# heading\n\noptions nvidia-rs gsp_abi="620"\noptions nvidia rm_api=580\n'
        self.assertEqual(list(self.cli["module_options"](config)), [("gsp_abi", "620")])


class InstalledCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.cli = self.bin / "nvdriverctl"
        shutil.copy2(SOURCE, self.cli)
        self.tools = self.root / "share/nvdriver/tools"
        self.tools.mkdir(parents=True)
        (self.tools / "dev_reload.sh").write_text(
            'printf "%s\\n" "$NV_RS_DEV_RELOAD_BDF" "$NV_RS_CUDA_LIBDIR" "$@"\nexit 17\n'
        )
        (self.tools / "dev_mode.sh").write_text('printf "%s\\n" "$1"\n')
        modinfo = self.bin / "modinfo"
        modinfo.write_text("#!/bin/sh\nprintf '%s:\\n' rm_api driver_version gsp_abi ga10x_gsp\n")
        modinfo.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}")

    def run_cli(self, *args):
        return subprocess.run(
            [self.cli, *args], cwd=self.root, env=self.env, capture_output=True, text=True,
        )

    def test_dev_mode_delegates_when_installed(self):
        result = self.run_cli("dev", "status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "status\n")

    def test_reload_forwards_explicit_profile_and_exit_status(self):
        module = self.root / "candidate.ko"
        module.touch()
        result = self.run_cli(
            "dev", "reload", "--bdf", "0000:0A:00.0", "--module", module.name,
            "--profile", "r620", "--libdir", "userspace",
        )
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            "0000:0a:00.0", str(self.root / "userspace"), str(module),
            "rm_api=620", "driver_version=620.73.04", "gsp_abi=620", "ga10x_gsp=0",
        ])

    def test_reload_requires_a_single_explicit_bdf(self):
        result = self.run_cli("dev", "reload", "--bdf", "*")
        self.assertEqual(result.returncode, 2)
        self.assertIn("expected a PCI address", result.stderr)


if __name__ == "__main__":
    unittest.main()
