"""Exercise firmware staging through the isolated installer command fixture."""
import importlib.util
from pathlib import Path
import unittest

PACKS = ("gv100.fw", "gm20x.fw", "gp100.fw", "gp10x.fw")
FIRMWARE = Path("nvidia-rs/580.178.04")
STAGED = Path("target/firmware") / FIRMWARE
RM_OBJECT = Path("nvidia-580.178.04/nvidia/nv-kernel.o_binary")


class InstallPreGspFirmware(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Reuse the full lifecycle fixture: all host mutations are whitelisted,
        # confined to its temporary tree, and checked for the inherited lock.
        spec = importlib.util.spec_from_file_location(
            "install_preflight_fixture",
            Path(__file__).with_name("test_install_dev_node_preflight.py"),
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        cls.fixture_class = module.InstallDeviceNodePreflightTests

    def exercise(self, staged, extract="1", **settings):
        case = self.fixture_class()
        try:
            case.setUp()
            work = case.root
            obj = work / "usr/src" / RM_OBJECT
            obj.parent.mkdir(parents=True)
            obj.touch()
            if staged:
                (work / STAGED).mkdir(parents=True, exist_ok=True)
            for name in staged:
                (work / STAGED / name).write_bytes(b"staged")
            (work / "tools/extract_gv100_firmware.py").write_text(f"""
from pathlib import Path
import os
import sys

if os.environ.get("NV_RS_LIFECYCLE_LOCK_FD"):
    raise RuntimeError("firmware extraction entered the privileged host phase")
with Path("extract-args").open("a") as log:
    print(*sys.argv[1:], file=log)
family = sys.argv[-1]
stage = Path({str(STAGED)!r})
stage.mkdir(parents=True, exist_ok=True)
for name in {PACKS!r} if family == "all" else (f"{{family}}.fw",):
    (stage / name).write_bytes(b"extracted")
""")
            options = {
                "BIND_DEV_NODES": "0", "CONFIGURE_MODPROBE": "0",
                "CONFIGURE_UDEV": "0", "EXTRACT_FIRMWARE": extract, **settings,
            }
            # Empty values exercise the installer's parameter-expansion defaults.
            result = case.invoke(**{
                name: "" if value is None else value for name, value in options.items()
            })
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            args = work / "extract-args"
            extracted = args.read_text().splitlines() if args.exists() else []
            extracted = [
                line.replace(str(work / "usr/src") + "/", "/usr/src/")
                for line in extracted
            ]
            installed = {
                pack.name: pack.read_bytes()
                for pack in (work / "lib/firmware" / FIRMWARE).glob("*.fw")
            }
            config = work / "etc/modprobe.d/nvdriver.conf"
            loaded = [
                event["args"][1:] for event in case.events
                if event["command"] == "modprobe" and event["args"][0] == "nvidia_rs"
            ]
            self.assertEqual(len(loaded), 1)
            return (extracted, installed, loaded[0],
                    config.read_text() if config.exists() else None)
        finally:
            case.doCleanups()

    def assert_extracts_missing_packs(self, staged, families):
        args, installed, _, _ = self.exercise(staged)
        self.assertEqual(args, [
            f"--rm-object /usr/src/{RM_OBJECT} --family {family}" for family in families
        ])
        self.assertEqual(installed, {
            name: b"staged" if name in staged else b"extracted" for name in PACKS
        })

    def test_extracts_when_any_pack_is_missing(self):
        for missing in PACKS:
            with self.subTest(missing=missing):
                self.assert_extracts_missing_packs(
                    [name for name in PACKS if name != missing], [Path(missing).stem]
                )

    def test_extracts_maxwell_and_pascal_when_only_volta_is_staged(self):
        self.assert_extracts_missing_packs(["gv100.fw"], ["gm20x", "gp100", "gp10x"])

    def test_extracts_with_no_staging_directory(self):
        self.assert_extracts_missing_packs([], ["all"])

    def test_skips_extraction_when_all_packs_are_staged(self):
        args, installed, _, _ = self.exercise(PACKS)
        self.assertEqual(args, [])
        self.assertEqual(installed, dict.fromkeys(PACKS, b"staged"))

    def test_extraction_opt_out_still_installs_staged_packs(self):
        args, installed, _, _ = self.exercise(["gv100.fw"], extract="0")
        self.assertEqual(args, [])
        self.assertEqual(installed, {"gv100.fw": b"staged"})

    def test_uvm_sysfs_compat_install_options(self):
        cases = (
            ("standalone defaults", None, None, {}, ["uvm_sysfs_compat=1"]),
            ("side by side", "0", "0", {}, []),
            ("without node binding", "0", "1", {}, []),
            ("without modprobe configuration", "1", "0", {}, []),
            ("keep stock loaded", "1", "1", {"UNLOAD_STOCK": "0"}, []),
            ("explicit override", "1", "1", {"MODPROBE_ARGS": "runtime_engines=1 uvm_sysfs_compat=0"},
             ["uvm_sysfs_compat=1", "uvm_sysfs_compat=0"]),
        )
        for name, bind_nodes, configure_modprobe, settings, expected in cases:
            with self.subTest(name=name):
                _, _, loaded, config = self.exercise(
                    PACKS, BIND_DEV_NODES=bind_nodes, CONFIGURE_MODPROBE=configure_modprobe, **settings,
                )
                self.assertEqual([arg for arg in loaded if arg.startswith("uvm_sysfs_compat=")], expected)
                if configure_modprobe == "0":
                    self.assertIsNone(config)
                else:
                    self.assertIsNotNone(config)
                    directives = [line.split() for line in config.splitlines()]
                    saved = [words[2:] for words in directives if words[:2] == ["options", "nvidia_rs"]]
                    self.assertEqual(saved, [loaded])


if __name__ == "__main__":
    unittest.main()
