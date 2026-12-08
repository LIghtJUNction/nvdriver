"""Exercise the EDU module's staging and Kbuild includes without a kernel toolchain."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


class GuestModuleBuildTests(unittest.TestCase):
    def test_external_target_uses_guest_kernel_header_probes(self):
        with tempfile.TemporaryDirectory() as work:
            scratch = Path(work)
            checkout = scratch / "checkout"
            script = checkout / "tools/vm/build_guest_test.sh"
            script.parent.mkdir(parents=True)
            shutil.copyfile(ROOT / "tools/vm/build_guest_test.sh", script)
            for name in ("abi", "kernel-open", "tests"):
                (checkout / name).symlink_to(ROOT / name, target_is_directory=True)
            external_target = scratch / "artifacts"
            external_target.mkdir()
            (checkout / "target").symlink_to(external_target, target_is_directory=True)

            # Run the actual staging commands and Makefile, skipping code generation.
            bin_dir = scratch / "bin"
            bin_dir.mkdir()
            for name in ("gcc", "ld", "objcopy", "python3"):
                (bin_dir / name).symlink_to(shutil.which("true"))
            kernel = scratch / "kernel"
            header = kernel / "include/linux/timer.h"
            header.parent.mkdir(parents=True)
            header.write_text("int timer_delete_sync(struct timer_list *);\n")
            (kernel / "Makefile").write_text(
                "src := $(realpath $(M))\n"
                "srctree := $(CURDIR)\n"
                "objtree := $(CURDIR)\n"
                "include $(src)/Makefile\n"
                "modules:\n"
                '\t@test -n "$(filter -DNV_RS_HAVE_TIMER_DELETE_SYNC,$(ccflags-y))"\n'
            )
            # Keep failures inside the fixture even if a selector is ignored.
            make = bin_dir / "make"
            make.write_text(
                '#!/bin/sh\n'
                'if [ "$1" = --no-print-directory ]; then\n'
                '  [ "$#" = 4 ] && [ "$2" = -f ] && [ "$3" = "$EXPECTED_GUEST_MAKEFILE" ] && '
                '[ "$4" = "KERNEL_OUTPUT=$EXPECTED_TREE" ] || '
                '{ echo "unexpected Rust make delegation" >&2; exit 97; }\n'
                '  printf "rust\\n" >> "$MAKE_LOG"\n'
                '  exit 0\n'
                'fi\n'
                '[ "$1" = -C ] && [ "$2" = "$EXPECTED_TREE" ] || '
                '{ echo "unexpected kernel tree: $2" >&2; exit 98; }\n'
                'printf "kernel\\n" >> "$MAKE_LOG"\n'
                f'exec "{shutil.which("make")}" "$@"\n'
            )
            make.chmod(0o755)
            for selector in ("KERNEL_OUTPUT", "SYSOUT", "KERNEL_SOURCES", "KDIR", "SYSSRC"):
                with self.subTest(selector=selector):
                    make_log = scratch / "make-calls.txt"
                    make_log.write_text("")
                    env = dict(os.environ, RUSTC="true", EXPECTED_TREE=str(kernel),
                               EXPECTED_GUEST_MAKEFILE=str(checkout / "tools/vm/guest_rust.mk"),
                               MAKE_LOG=str(make_log), PATH=f"{bin_dir}:{os.environ['PATH']}")
                    for name in ("KERNEL_OUTPUT", "SYSOUT", "KERNEL_SOURCES", "KDIR", "SYSSRC"):
                        env.pop(name, None)
                    env[selector] = str(kernel)
                    result = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(make_log.read_text().splitlines(), ["rust", "kernel"])


if __name__ == "__main__":
    unittest.main()
