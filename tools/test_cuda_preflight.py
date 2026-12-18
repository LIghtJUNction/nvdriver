#!/usr/bin/env python3
"""Compatibility scenarios for read-only CUDA restart preflight."""

import importlib.util
import copy
import hashlib
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock


spec = importlib.util.spec_from_file_location("cuda_preflight", Path(__file__).with_name("cuda_preflight.py"))
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)


def golden_fixture(driver="stock 580.178.04"):
    return {"driver": driver, "workloads": {
        name: [{"kind": "ioctl", "node": "ctl", "nr": 210, "status": "ok"}]
        for name in ("nvidia-smi-L", "nvidia-smi", "cuda-basic")
    }}


def matched():
    return {
        "kernel": "7.3.6-arch1-1", "boot_id": "new-boot",
        "loaded": {"present": True, "state": "live", "srcversion": "AE8961008BA81E61FFD436A", "build_id": "abc123",
                   "parameters": {"rm_api": "580", "driver_version": "580.178.04", "gsp_abi": "620", "ga10x_gsp": "Y"}},
        "candidate": {"srcversion": "AE8961008BA81E61FFD436A", "build_id": "abc123", "sha256": "candidate-hash", "vermagic": "7.3.6-arch1-1 SMP preempt mod_unload",
                      "parameter_names": ["pci_target", "runtime_engines", "rm_api", "driver_version"]},
        "installed": {"srcversion": "AE8961008BA81E61FFD436A"},
        "libraries": {name: {"resolved": f"/isolated/{prefix}.so.580.178.04", "version": "580.178.04"}
                      for name, prefix in (("cuda", "libcuda"), ("nvml", "libnvidia-ml"))},
        "golden": {"path": "/golden.json", "driver": "stock 580.178.04", "error": None},
    }


def codes(report):
    return {item["code"] for item in report["blockers"]}


class CompatibilityTests(unittest.TestCase):
    def test_module_digest_without_python311_helper_preserves_read_errors(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "fixture.ko"
            data = bytes(range(256)) * 8193
            path.write_bytes(data)
            with mock.patch.dict(hashlib.__dict__), mock.patch.object(
                preflight, "command", side_effect=[
                    ("fixture-source", None), ("fixture SMP", None), ("rm_api:uint", None),
                ],
            ):
                hashlib.__dict__.pop("file_digest", None)
                result = preflight.module_metadata(path)
            self.assertEqual(result["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(result["srcversion"], "fixture-source")
            self.assertEqual(result["errors"], [])
            with mock.patch.object(preflight, "command", return_value=("", None)), mock.patch.object(
                preflight, "sha256_file", side_effect=OSError("fixture read failure"),
            ):
                unreadable = preflight.module_metadata(path)
            self.assertIsNone(unreadable["sha256"])
            self.assertEqual(unreadable["errors"], ["fixture read failure"])

    def test_matched_metadata_only_permits_next_probe(self):
        report = preflight.evaluate(matched())
        self.assertEqual(report["status"], "ready_for_bounded_probe")
        self.assertEqual(report["module_identity"]["status"], "metadata_match")
        self.assertIsNone(report["module_identity"]["loaded_binary_sha256"])

    def test_actual_old_boot_configuration_is_blocked(self):
        data = matched()
        data["loaded"]["srcversion"] = "5BF3066DA5437ED9A486B3A"
        data["loaded"]["parameters"].update(rm_api="620", driver_version="(null)")
        for item in data["libraries"].values():
            item["version"] = "620.73.04"
        data["golden"]["driver"] = "stock 620.73.04"
        report = preflight.evaluate(data)
        self.assertTrue({"loaded_candidate_mismatch", "client_abi_mismatch", "cuda_library_mismatch", "nvml_library_mismatch", "golden_mismatch"}.issubset(codes(report)))
        self.assertEqual(report["loaded_reported_version"], "620.73.04")

    def test_empty_charp_uses_the_abi_default(self):
        for value in ("", "(null)"):
            with self.subTest(value=value):
                data = matched()
                data["loaded"]["parameters"]["driver_version"] = value
                report = preflight.evaluate(data)
                self.assertEqual(report["blockers"], [])
                self.assertEqual(report["loaded_reported_version"], "580.178.04")
                self.assertTrue(report["reported_version_defaulted"])

    def test_same_srcversion_different_build_is_blocked(self):
        data = matched()
        data["loaded"]["build_id"] = "different-build"
        self.assertIn("loaded_build_id_mismatch", codes(preflight.evaluate(data)))

    def test_unreadable_version_is_not_assumed_to_be_default(self):
        data = matched()
        data["loaded"]["parameters"]["driver_version"] = None
        self.assertIn("client_abi_mismatch", codes(preflight.evaluate(data)))

    def test_unknown_build_id_is_never_binary_identity(self):
        data = matched()
        data["loaded"]["build_id"] = None
        report = preflight.evaluate(data)
        self.assertEqual(report["status"], "blocked")
        self.assertIn("module_build_id_unknown", codes(report))
        self.assertEqual(report["module_identity"]["status"], "unknown")
        self.assertIsNone(report["module_identity"]["build_id_match"])
        self.assertIsNone(report["module_identity"]["loaded_binary_sha256"])

    def test_missing_candidate_build_id_blocks_matching_srcversion(self):
        data = matched()
        data["candidate"]["build_id"] = None
        report = preflight.evaluate(data)
        self.assertEqual(report["status"], "blocked")
        self.assertIn("module_build_id_unknown", codes(report))
        self.assertEqual(report["module_identity"]["status"], "unknown")
        self.assertTrue(report["module_identity"]["srcversion_match"])

    def test_missing_wrong_and_candidate_goldens_are_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            for driver in (None, "stock 620.73.04", "ours 580.178.04", "stock 580.65.06"):
                with self.subTest(driver=driver):
                    path = Path(tmp) / "golden.json"
                    path.write_text(json.dumps(golden_fixture(driver)))
                    data = matched()
                    data["golden"] = preflight.load_golden(path)
                    self.assertIn("golden_mismatch", codes(preflight.evaluate(data)))
            data = matched()
            data["golden"] = preflight.load_golden(None)
            self.assertIn("golden_mismatch", codes(preflight.evaluate(data)))

    def test_exact_golden_version_allows_description(self):
        data = matched()
        data["golden"]["driver"] = "stock 580.178.04 (fixture)"
        self.assertEqual(preflight.evaluate(data)["blockers"], [])
        data["golden"]["driver"] = "stock 580.178.040 (fixture)"
        self.assertIn("golden_mismatch", codes(preflight.evaluate(data)))

    def test_load_golden_requires_complete_comparable_workloads(self):
        invalid = [None, [], "not an object", {"driver": "stock 580.178.04"},
                   {"driver": "stock 580.178.04", "workloads": []}]
        for name in golden_fixture()["workloads"]:
            missing = golden_fixture()
            del missing["workloads"][name]
            invalid.append(missing)
            for steps in ([], {}, "not steps", [None], [1], [{}],
                          [{"kind": "free"}], [{"kind": 7, "status": 0}]):
                value = golden_fixture()
                value["workloads"][name] = steps
                invalid.append(value)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "golden.json"
            for value in invalid:
                with self.subTest(golden=value):
                    path.write_text(json.dumps(value))
                    loaded = preflight.load_golden(path)
                    self.assertIsNotNone(loaded["error"])
                    data = matched()
                    data["golden"] = loaded
                    self.assertIn("golden_mismatch", codes(preflight.evaluate(data)))

    def test_load_golden_accepts_real_comparator_step_kinds_without_mutation(self):
        value = golden_fixture()
        value["workloads"]["nvidia-smi-L"] = [
            {"kind": "control", "cmd": 0x2080014B, "size": 5, "status": 0,
             "inforom_object": "4f454d"},
            {"kind": "alloc", "class": 0xC56F, "size": 32, "status": 0},
            {"kind": "free", "status": 0},
            {"kind": "ioctl", "node": "uvm", "nr": 1, "status": "ok", "rm_status": 0},
        ]
        original = copy.deepcopy(value)
        self.assertIs(preflight.validate_golden(value), value)
        self.assertEqual(value, original)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "golden.json"
            for driver in ("stock 580.178.04 (fixture)", "stock 620.73.04 (fixture)"):
                with self.subTest(driver=driver):
                    value["driver"] = driver
                    path.write_text(json.dumps(value))
                    loaded = preflight.load_golden(path)
                    self.assertIsNone(loaded["error"])
                    self.assertEqual(loaded["driver"], driver)

    def test_golden_rejects_malformed_normalized_step_fields(self):
        numeric_steps = [
            ({"kind": "control", "cmd": 1, "size": 4, "status": 0}, ("cmd", "size", "status")),
            ({"kind": "alloc", "class": 1, "size": 4, "status": 0}, ("class", "size", "status")),
            ({"kind": "free", "status": 0}, ("status",)),
            ({"kind": "ioctl", "node": "ctl", "nr": 1, "status": "ok", "rm_status": 0}, ("nr", "rm_status")),
        ]
        invalid = [{"kind": "unknown", "status": 0}]
        for template, fields in numeric_steps:
            for field in fields:
                if field != "rm_status":
                    missing = dict(template)
                    missing.pop(field)
                    invalid.append(missing)
                for value in (None, [], {}, True, False, -1, 1.5, "0"):
                    invalid.append({**template, field: value})
        ioctl = {"kind": "ioctl", "node": "ctl", "nr": 1, "status": "ok"}
        for value in (None, [], {}, True, 0, "", " "):
            invalid.append({**ioctl, "node": value})
        for value in (None, [], {}, True, 0, "", "0", "error", "errno", "errno-1"):
            invalid.append({**ioctl, "status": value})
        for value in (None, [], {}, True, 0):
            invalid.append({**numeric_steps[0][0], "inforom_object": value})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "golden.json"
            for step in invalid:
                with self.subTest(step=step):
                    data = golden_fixture()
                    data["workloads"]["nvidia-smi"] = [step]
                    path.write_text(json.dumps(data))
                    self.assertIsNotNone(preflight.load_golden(path)["error"])

    def test_golden_accepts_normalized_errno_and_nonzero_rm_status(self):
        data = golden_fixture()
        data["workloads"]["cuda-basic"] = [
            {"kind": "ioctl", "node": "uvm", "nr": 1, "status": "errno22"},
            {"kind": "ioctl", "node": "uvm", "nr": 2, "status": "ok", "rm_status": 86},
            {"kind": "control", "cmd": 1, "size": 0, "status": 87},
        ]
        self.assertIs(preflight.validate_golden(data), data)

    def test_obsolete_boot_parameter_and_abi_are_reported_without_mutation(self):
        config = """options unrelated secret=do-not-retain
options nvidia_rs pci_target=* runtime_engines=1 rm_api=620 experimental_r620_ada=1
options nvidia-rs registry-dwords=\"a=1;b=2\"
alias nvidia test
"""
        data = matched()
        data["modprobe_options"] = preflight.module_options(config)
        report = preflight.evaluate(data)
        self.assertEqual(report["blockers"], [])
        self.assertNotIn("unrelated", str(data["modprobe_options"]))
        self.assertTrue(any("experimental_r620_ada" in item for item in report["warnings"]))
        self.assertTrue(any("rm_api=620" in item for item in report["warnings"]))
        self.assertIn({"name": "registry_dwords", "value": "a=1;b=2"}, data["modprobe_options"]["options"])

    def test_wrong_kernel_and_unloading_module_are_blocked(self):
        data = matched()
        data["loaded"]["state"] = "going"
        data["kernel"] = "different-kernel"
        self.assertTrue({"module_not_live", "kernel_mismatch"}.issubset(codes(preflight.evaluate(data))))

    def test_installed_old_module_warns_about_next_boot(self):
        data = matched()
        data["installed"]["srcversion"] = "old-build"
        report = preflight.evaluate(data)
        self.assertTrue(any("next boot" in item for item in report["warnings"]))

    def test_isolated_directory_needs_real_loader_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, soname in preflight.SONAMES.items():
                prefix = soname.removesuffix(".1")
                target = root / (prefix + ".580.178.04")
                target.write_bytes(b"fixture")
                self.assertIsNone(preflight.resolve_libraries(root)[name]["version"])
                (root / soname).symlink_to(target.name)
                self.assertEqual(preflight.resolve_libraries(root)[name]["version"], "580.178.04")

    def test_elf_build_id_is_read_from_a_note_section(self):
        note = struct.pack("<III", 4, 4, 3) + b"GNU\0" + b"\x11\x22\x33\x44"
        header = bytearray(64)
        header[:7] = b"\x7fELF\x02\x01\x01"
        struct.pack_into("<Q", header, 40, 64)
        struct.pack_into("<HH", header, 58, 64, 2)
        section = bytearray(64)
        struct.pack_into("<I", section, 4, 7)
        struct.pack_into("<QQ", section, 24, 192, len(note))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "module.ko"
            path.write_bytes(header + bytes(64) + section + note)
            self.assertEqual(preflight.elf_build_id(path), "11223344")
            path.write_bytes(header + bytes(64) + section + note[:14])
            self.assertIsNone(preflight.elf_build_id(path))


if __name__ == "__main__":
    unittest.main()
