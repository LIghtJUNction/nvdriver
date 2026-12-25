"""Offline tests of the Arch mkinitcpio drop-in; use only synthetic paths."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
DROPIN = ROOT / "packaging/arch/50-nvdriver.conf"


class MkinitcpioDropinTests(unittest.TestCase):
    def run_fixture(self, declarations, kernel="7.3.6-arch1-2"):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = DROPIN.read_text()
            for path in (
                "/usr/lib/udev/rules.d",
                "/usr/local/lib/udev/rules.d",
                "/etc/udev/rules.d",
                "/etc/nvdriver",
            ):
                source = source.replace(path, str(root / path.lstrip("/")))
            dropin = root / "dropin.conf"
            dropin.write_text(source)
            harness = r'''
set -eu
modinfo() {
    # Only the stock nvidia_drm module exists in this simulated kernel.
    [[ "${*: -1}" == nvidia_drm ]]
}
add_symlink() { printf 'unexpected symlink hook\n' >&2; return 1; }
''' + declarations + r'''
source "$1"
printf 'M:%s\n' "${MODULES[@]}"
printf 'F:%s\n' "${FILES[@]}"
'''
            result = subprocess.run(
                ["bash", "-c", harness, "bash", str(dropin)],
                env=dict(os.environ, KERNELVERSION=kernel),
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.splitlines(), result.stderr

    def test_exported_indexed_arrays_keep_all_unrelated_entries(self):
        output, errors = self.run_fixture(
            'declare -ax MODULES=(nvidia ext4 vfio_pci nvidia-drm nvidia_uvm? nvidia_rs)\n'
            'declare -ax FILES=(/etc/first "/etc/second file")\n'
        )
        self.assertEqual(output, [
            "M:ext4", "M:vfio_pci", "M:nvidia-drm", "M:nvidia_rs",
            "F:/etc/first", "F:/etc/second file",
        ])
        self.assertIn("skipping missing module nvidia ", errors)
        self.assertIn("skipping missing module nvidia_uvm ", errors)

    def test_plain_indexed_arrays_keep_order_and_duplicates(self):
        output, _ = self.run_fixture(
            'MODULES=(ext4 nvidia_modeset ext4 nvidia-drm)\n'
            'FILES=(/etc/first /etc/second)\n'
        )
        self.assertEqual(output, [
            "M:ext4", "M:ext4", "M:nvidia-drm", "F:/etc/first", "F:/etc/second",
        ])

    def test_scalar_values_are_still_split(self):
        output, _ = self.run_fixture(
            'MODULES="nvidia ext4 vfio_pci nvidia-drm"\n'
            'FILES="/etc/one /etc/two"\n'
        )
        self.assertEqual(output, [
            "M:ext4", "M:vfio_pci", "M:nvidia-drm", "F:/etc/one", "F:/etc/two",
        ])

    def test_missing_kernel_preserves_stock_modules(self):
        output, errors = self.run_fixture(
            'declare -ax MODULES=(nvidia ext4 vfio_pci)\n'
            'declare -ax FILES=(/etc/one /etc/two)\n',
            kernel="none",
        )
        self.assertEqual(output, [
            "M:nvidia", "M:ext4", "M:vfio_pci", "F:/etc/one", "F:/etc/two",
        ])
        self.assertEqual(errors, "")


if __name__ == "__main__":
    unittest.main()
