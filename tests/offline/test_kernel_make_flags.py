"""Verify incremental rebuilds using the production Rust library recipe."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class KernelMakeFlagsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = self.root = Path(tmp.name)
        for name in ("utils.mk", "src/nvidia/Makefile", "tools/timer-timeout-build-product.py",
                     "src/common/abi/src/lib.rs"):
            destination = root / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, destination)
        for name in ("src/nvidia/src", "src/nvidia/kernel", "kernel-open/nvidia", "headers"):
            (root / name).mkdir(parents=True)
        library = self.library = root / "kernel-open/nvidia/libnv_rs_abi.rlib"
        compiler = self.compiler = root / "record-arguments"
        compiler.write_text('#!/bin/sh\nfor output do :; done\nprintf "%s\\n" "$@" > "$output"\n')
        compiler.chmod(0o755)
        self.env = dict(os.environ, LC_ALL="C", RUSTC=str(compiler), NV_RS_ARCH="x86_64", KERNEL_OUTPUT=str(root / "headers"))

        for name in ("MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES"):
            self.env.pop(name, None)

    def make(self, *args, check=True):
        return subprocess.run(["make", "-C", str(self.root / "src/nvidia"), *map(str, args)],
                              env=self.env, capture_output=True, text=True, check=check)

    def test_changing_ibt_rebuilds_an_existing_rust_library_once(self):
        self.make(self.library, "NV_RS_KERNEL_IBT=0")
        self.assertNotIn("cf-protection=branch", self.library.read_text().splitlines())
        self.make(self.library, "NV_RS_KERNEL_IBT=1")
        self.assertIn("cf-protection=branch", self.library.read_text().splitlines())
        self.assertNotIn("--crate-name", self.make(self.library, "NV_RS_KERNEL_IBT=1").stdout)

    def test_missing_compiler_fails_even_with_cached_library(self):
        self.make(self.library, "NV_RS_KERNEL_IBT=0")
        for compiler in ("", str(self.root / "missing-rustc")):
            for force in ([], ["-B"]):
                with self.subTest(compiler=compiler, force=force):
                    proc = self.make(*force, self.library, f"RUSTC={compiler}",
                                     "NV_RS_KERNEL_IBT=0", check=False)
                    self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertIn("rustc not found", proc.stderr)
                    self.assertNotIn("(ignored)", proc.stderr)

    def test_clean_does_not_require_compiler(self):
        self.make(self.library)
        self.make("clean", "RUSTC=")
        self.assertFalse(self.library.exists())

    def test_nonzero_compiler_exit_is_fatal(self):
        self.make(self.library)
        self.compiler.write_text("#!/bin/sh\nexit 23\n")
        proc = self.make("-B", self.library, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Error 23", proc.stderr)
        self.assertNotIn("(ignored)", proc.stderr)


if __name__ == "__main__":
    unittest.main()
