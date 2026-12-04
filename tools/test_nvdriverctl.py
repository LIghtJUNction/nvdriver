#!/usr/bin/env python3
"""Check profile changes and script delegation using a temporary installation."""

import os
from pathlib import Path
import runpy
import shlex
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


class DevModeTests(unittest.TestCase):
    legacy_rule = (
        '# Development mode (tools/dev_mode.sh): root-only nvdriver nodes, so no desktop process\n'
        '# keeps nvidia_rs pinned and tools/dev_reload.sh can replace the module without a reboot.\n'
        'SUBSYSTEM=="misc", KERNEL=="nvidia-rs-rmapi-ctl|nvidia-rs-rmapi-gpu[0-9]*|nvidia-rs-uvm", '
        'GROUP:="root", MODE:="0600", TAG-="uaccess"\n'
    )

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.marker = self.root / "etc/nvdriver/dev-mode"
        self.legacy = self.root / "etc/udev/rules.d/62-nvdriver-dev.rules"
        self.devices = self.root / "dev"
        self.devices.mkdir()
        self.legacy.parent.mkdir(parents=True)
        self.script = self.root / "dev_mode.sh"
        script = SOURCE.with_name("dev_mode.sh").read_text()
        for original, replacement in (
            ("MARKER=/etc/nvdriver/dev-mode", f"MARKER={shlex.quote(str(self.marker))}"),
            ("LEGACY_RULE=/etc/udev/rules.d/62-nvdriver-dev.rules", f"LEGACY_RULE={shlex.quote(str(self.legacy))}"),
            ("DEVICE_DIR=/dev", f"DEVICE_DIR={shlex.quote(str(self.devices))}"),
        ):
            self.assertIn(original, script)
            script = script.replace(original, replacement)
        self.script.write_text(script)
        mock_id = self.root / "id"
        mock_id.write_text("#!/bin/sh\nprintf '0\\n'\n")
        mock_id.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}")

    def run_mode(self, action, *, check=True):
        return subprocess.run(
            ["sh", self.script, action], env=self.env, capture_output=True, text=True, check=check,
        )

    def test_switch_changes_marker_and_leaves_current_device_mode(self):
        node = self.devices / "nvidia-rs-rmapi-ctl"
        node.touch(mode=0o660)
        node.chmod(0o660)
        self.assertIn("development mode: off", self.run_mode("status").stdout)
        self.run_mode("on")
        self.run_mode("on")
        self.assertEqual(self.marker.read_bytes(), b"")
        self.assertEqual(self.marker.parent.stat().st_mode & 0o777, 0o755)
        status = self.run_mode("status").stdout
        self.assertIn("development mode: on", status)
        self.assertIn("nvidia-rs-rmapi-ctl", status)
        self.run_mode("off")
        self.run_mode("off")
        self.assertFalse(self.marker.exists())
        self.assertEqual(node.stat().st_mode & 0o777, 0o660)

    def test_migration_preserves_enabled_mode(self):
        self.legacy.write_text(self.legacy_rule)
        self.run_mode("migrate")
        self.assertTrue(self.marker.exists())
        self.assertFalse(self.legacy.exists())
        self.run_mode("migrate")

    def test_off_removes_a_managed_legacy_rule(self):
        self.legacy.write_text(self.legacy_rule)
        self.run_mode("off")
        self.assertFalse(self.legacy.exists())
        self.assertFalse(self.marker.exists())

    def test_custom_legacy_rule_is_preserved(self):
        custom = 'KERNEL=="nvidia*", MODE="0640"\n'
        self.legacy.write_text(custom)
        for action in ("on", "off", "migrate"):
            result = self.run_mode(action, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("preserving local udev override", result.stderr)
            self.assertEqual(self.legacy.read_text(), custom)
            self.assertFalse(self.marker.exists())

    def test_initramfs_carries_rule_and_marker_when_enabled(self):
        source = SOURCE.parents[1] / "packaging/arch/50-nvdriver.conf"
        dropin = self.root / "50-nvdriver.conf"
        rule = self.root / "usr/lib/udev/rules.d/62-nvdriver-dev.rules"
        local_rule = self.root / "usr/local/lib/udev/rules.d/62-nvdriver-dev.rules"
        for original in (rule, local_rule):
            original.parent.mkdir(parents=True)
        rule.touch()
        dropin.write_text(source.read_text().replace(" in /usr/lib/", f" in {self.root}/usr/lib/")
            .replace("    /usr/local/", f"    {self.root}/usr/local/")
            .replace("    /etc/", f"    {self.root}/etc/")
            .replace(" /etc/nvdriver/dev-mode;", f" {self.marker};"))

        def configured_files():
            return subprocess.check_output(
                ["bash", "-c", 'FILES=(/unrelated); source "$1"; printf "%s\\n" "${FILES[@]}"', "bash", dropin],
                env=self.env, text=True,
            ).splitlines()

        self.assertEqual(configured_files(), ["/unrelated", str(rule)])
        self.run_mode("on")
        self.assertEqual(configured_files(), ["/unrelated", str(rule), str(self.marker)])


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

    def test_reload_check_delegates_without_dropping_the_module(self):
        module = self.root / "candidate.ko"
        module.touch()
        result = self.run_cli("dev", "reload", "--check", "--bdf", "0000:01:00.0", "--module", module.name)
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["0000:01:00.0", "", "--check", str(module)])


if __name__ == "__main__":
    unittest.main()
