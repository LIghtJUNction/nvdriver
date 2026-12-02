#!/usr/bin/env python3
"""Read-only compatibility check before the unified R580 CUDA replay.

This does not load libraries, open GPU nodes, change modules, or run a workload.
It checks metadata for the intended replay; dev_health.sh is still required.
"""

import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import struct
import subprocess
import sys


TARGET_VERSION = "580.178.04"
TARGET_ABI = "580"
SONAMES = {"cuda": "libcuda.so.1", "nvml": "libnvidia-ml.so.1"}


def command(*args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, str(error)
    if result.returncode:
        return None, result.stderr.strip() or f"exit {result.returncode}"
    return result.stdout.strip(), None


def note_build_id(data, endian="<"):
    offset = 0
    while offset + 12 <= len(data):
        namesz, descsz, kind = struct.unpack_from(endian + "III", data, offset)
        name_start = offset + 12
        desc_start = name_start + ((namesz + 3) & ~3)
        end = desc_start + descsz
        if end > len(data) or name_start + namesz > len(data):
            return None
        if kind == 3 and data[name_start:name_start + namesz] == b"GNU\0":
            return data[desc_start:end].hex()
        offset = desc_start + ((descsz + 3) & ~3)
    return None


def elf_build_id(path):
    """Read SHT_NOTE sections in an uncompressed ELF module; unknown is None."""
    try:
        with Path(path).open("rb") as stream:
            header = stream.read(64)
            if header[:4] != b"\x7fELF" or len(header) < 64:
                return None
            elf64 = header[4] == 2
            if header[4] not in (1, 2) or header[5] not in (1, 2):
                return None
            endian = "<" if header[5] == 1 else ">"
            shoff = struct.unpack_from(endian + ("Q" if elf64 else "I"), header, 40 if elf64 else 32)[0]
            entsize, count = struct.unpack_from(endian + "HH", header, 58 if elf64 else 46)
            minimum = 64 if elf64 else 40
            if not shoff or entsize < minimum:
                return None
            stream.seek(0, 2)
            size = stream.tell()
            if count == 0:
                stream.seek(shoff)
                section = stream.read(minimum)
                if len(section) < minimum:
                    return None
                count = struct.unpack_from(endian + ("Q" if elf64 else "I"), section, 32 if elf64 else 20)[0]
            if count > 65536 or shoff + count * entsize > size:
                return None
            for index in range(count):
                stream.seek(shoff + index * entsize)
                section = stream.read(minimum)
                if struct.unpack_from(endian + "I", section, 4)[0] != 7:
                    continue
                offset, length = struct.unpack_from(endian + ("QQ" if elf64 else "II"), section, 24 if elf64 else 16)
                if length > 1048576 or offset + length > size:
                    continue
                stream.seek(offset)
                found = note_build_id(stream.read(length), endian)
                if found:
                    return found
    except (OSError, struct.error):
        pass
    return None


def module_metadata(path):
    path = Path(path)
    result = {"path": str(path), "srcversion": None, "vermagic": None,
              "sha256": None, "build_id": None, "parameter_names": None, "errors": []}
    if not path.is_file():
        result["errors"].append("module file is unavailable")
        return result
    for field in ("srcversion", "vermagic"):
        result[field], error = command("modinfo", "-F", field, str(path))
        if error:
            result["errors"].append(f"{field}: {error}")
    parameters, error = command("modinfo", "-p", str(path))
    if error:
        result["errors"].append(f"parameters: {error}")
    else:
        result["parameter_names"] = sorted({line.split(":", 1)[0].replace("-", "_")
                                            for line in parameters.splitlines() if ":" in line})
    try:
        with path.open("rb") as stream:
            result["sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError as error:
        result["errors"].append(str(error))
    result["build_id"] = elf_build_id(path)
    return result


def library_metadata(path, source):
    result = {"path": str(path) if path else None, "resolved": None,
              "version": None, "source": source, "version_basis": "resolved filename"}
    if path is not None:
        path = Path(path)
        if path.is_file():
            resolved = path.resolve()
            result["resolved"] = str(resolved)
            match = re.fullmatch(r"lib(?:cuda|nvidia-ml)\.so\.(\d+\.\d+\.\d+)", resolved.name)
            if match:
                result["version"] = match.group(1)
    return result


def resolve_libraries(libdir=None):
    if libdir is not None:
        return {name: library_metadata(Path(libdir) / soname, "explicit --libdir")
                for name, soname in SONAMES.items()}
    cache, error = command("ldconfig", "-p")
    architecture = {"x86_64": "x86-64", "aarch64": "AArch64"}.get(os.uname().machine)
    search = [Path(entry or ".") for entry in re.split("[:;]", os.environ["LD_LIBRARY_PATH"])] if os.environ.get("LD_LIBRARY_PATH") else []
    result = {}
    for name, soname in SONAMES.items():
        path = next((directory / soname for directory in search if (directory / soname).is_file()), None)
        source = "LD_LIBRARY_PATH"
        if path is None:
            source = "ldconfig cache"
            for line in (cache or "").splitlines():
                parts = line.strip().split(" => ", 1)
                if len(parts) == 2 and parts[0].startswith(soname + " ") and (not architecture or architecture in parts[0]):
                    path = Path(parts[1])
                    break
        result[name] = library_metadata(path, source)
        if path is None and error:
            result[name]["error"] = error
    return result


def load_golden(path):
    result = {"path": str(path) if path else None, "driver": None, "error": None}
    if path is None:
        result["error"] = "An explicit stock R580 golden is required."
        return result
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        result["driver"] = data.get("driver") if isinstance(data, dict) else None
        if not isinstance(result["driver"], str):
            result["error"] = "Golden has no string driver metadata."
    except (OSError, UnicodeError, ValueError) as error:
        result["error"] = str(error)
    return result


def stock_version(driver):
    match = re.match(r"^stock (\d+\.\d+\.\d+)(?:\s|$)", driver) if isinstance(driver, str) else None
    return match.group(1) if match else None


def module_options(config):
    """Keep only the target module's consolidated modprobe options."""
    result = {"lines": [], "options": [], "error": None}
    for line in (config or "").splitlines():
        if not re.match(r"^\s*options\s+nvidia[-_]rs(?:\s|$)", line):
            continue
        result["lines"].append(line.strip())
        try:
            words = shlex.split(line, comments=True)
        except ValueError as error:
            result["error"] = str(error)
            continue
        for word in words[2:]:
            name, separator, value = word.partition("=")
            result["options"].append({"name": name.replace("-", "_"),
                                      "value": value if separator else None})
    return result


def collect(module, golden, libdir=None, sysroot=Path("/sys"), procroot=Path("/proc")):
    errors = []

    def read(path):
        try:
            return path.read_text().strip()
        except OSError as error:
            errors.append(f"{path}: {error}")
            return None

    root = Path(sysroot) / "module/nvidia_rs"
    loaded = {"present": root.is_dir(), "state": read(root / "initstate"),
              "srcversion": read(root / "srcversion"), "build_id": None,
              "parameters": {key: read(root / "parameters" / key)
                             for key in ("rm_api", "driver_version", "gsp_abi", "ga10x_gsp")}}
    try:
        loaded["build_id"] = note_build_id((root / "notes/.note.gnu.build-id").read_bytes(), "<" if sys.byteorder == "little" else ">")
    except OSError:
        pass
    installed, installed_error = command("modinfo", "-F", "filename", "nvidia_rs")
    config, config_error = command("modprobe", "--showconfig")
    boot_options = module_options(config)
    if config_error:
        boot_options["error"] = config_error
    return {"observed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "boot_id": read(Path(procroot) / "sys/kernel/random/boot_id"),
            "kernel": os.uname().release, "loaded": loaded,
            "candidate": module_metadata(module),
            "installed": module_metadata(installed) if installed else {"path": None, "errors": [installed_error]},
            "modprobe_options": boot_options,
            "libraries": resolve_libraries(libdir), "golden": load_golden(golden),
            "metadata_read_errors": errors}


def evaluate(snapshot):
    blockers = []
    warnings = []

    def block(code, message, next_step):
        blockers.append({"code": code, "message": message, "next_step": next_step})

    loaded = snapshot["loaded"]
    candidate = snapshot["candidate"]
    params = loaded.get("parameters", {})
    if not loaded.get("present") or loaded.get("state") != "live":
        block("module_not_live", f"Loaded nvidia_rs state is {loaded.get('state')!r}.", "Resolve module health before any GPU operation; do not replay an uncertain unload.")
    src_match = None
    if loaded.get("srcversion") and candidate.get("srcversion"):
        src_match = loaded["srcversion"] == candidate["srcversion"]
        if not src_match:
            block("loaded_candidate_mismatch", "The loaded module and candidate have different srcversion values.", "Use the validated module through the project's authorized reload/boot procedure; editing or rebuilding the source alone does not replace the loaded module.")
    else:
        block("module_identity_unknown", "Loaded/candidate srcversion cannot be compared.", "Make the candidate and readable module metadata available before selecting a hardware test.")
    build_match = None
    if loaded.get("build_id") and candidate.get("build_id"):
        build_match = loaded["build_id"] == candidate["build_id"]
        if not build_match:
            block("loaded_build_id_mismatch", "The loaded and candidate GNU build IDs differ.", "Reconcile which build is running before using candidate validation results.")
    else:
        block("module_build_id_unknown", "Loaded/candidate GNU build IDs cannot both be read; srcversion alone does not identify the Rust payload.", "Read and compare both GNU build IDs before applying the candidate validation receipt.")
    vermagic = candidate.get("vermagic") or ""
    if not vermagic or vermagic.split()[0] != snapshot["kernel"]:
        block("kernel_mismatch", "Candidate vermagic does not match the running kernel, or is unavailable.", "Build the candidate for the running kernel and retain its validation receipt.")
    abi = params.get("rm_api")
    reported = params.get("driver_version")
    defaulted = reported in ("", "(null)")
    if defaulted:
        reported = {"580": TARGET_VERSION, "620": "620.73.04"}.get(abi)
    if abi != TARGET_ABI or reported != TARGET_VERSION:
        block("client_abi_mismatch", f"Loaded rm_api={abi!r}, reported version={reported!r}; the unified candidate requires {TARGET_ABI}/{TARGET_VERSION}.", "Prepare a matched R580 module and userspace environment; preserve the historical R620 captures.")
    for name, library in snapshot["libraries"].items():
        if library.get("version") != TARGET_VERSION:
            block(f"{name}_library_mismatch", f"{name} library resolves to {library.get('resolved')!r}, filename version={library.get('version')!r}.", f"Provide the exact {TARGET_VERSION} library and its {SONAMES[name]} loader entry, optionally using an isolated --libdir.")
    golden = snapshot["golden"]
    if golden.get("error") or stock_version(golden.get("driver")) != TARGET_VERSION:
        block("golden_mismatch", f"Matching stock golden is unavailable: driver={golden.get('driver')!r}; {golden.get('error') or 'wrong driver metadata'}", "Select a genuine stock 580.178.04 capture; never relabel the R620 golden or generate a golden from the candidate.")
    installed = snapshot.get("installed", {})
    if any(installed.get(key) and candidate.get(key) and installed[key] != candidate[key]
           for key in ("srcversion", "build_id")):
        warnings.append("The installed module differs from the candidate; the next boot may load an older build again. Review the installation and initramfs through the project's authorized procedure.")
    boot_options = snapshot.get("modprobe_options", {})
    if boot_options.get("error"):
        warnings.append("Next-boot modprobe options could not be fully inspected: " + boot_options["error"])
    supported = candidate.get("parameter_names")
    options = boot_options.get("options", [])
    if options and supported is None:
        warnings.append("Candidate parameter names are unavailable; next-boot option compatibility remains unknown.")
    elif supported is not None:
        unknown = sorted({option["name"] for option in options if option["name"] not in supported})
        if unknown:
            warnings.append("Next-boot modprobe options include parameters absent from this candidate: " + ", ".join(unknown) + ". Review them before installing or booting this candidate.")
    wrong_abis = sorted({str(option["value"]) for option in options
                         if option["name"] == "rm_api" and option["value"] != TARGET_ABI})
    if wrong_abis:
        warnings.append("Next-boot modprobe options include rm_api=" + ", ".join(wrong_abis) + "; the unified candidate requires rm_api=580. The current loaded parameters do not update boot configuration.")
    identity = "mismatch" if False in (src_match, build_match) else ("metadata_match" if src_match is True and build_match is True else "unknown")
    return {"schema": "nvdriver-cuda-preflight-v1", "status": "blocked" if blockers else "ready_for_bounded_probe",
            "target": {"rm_api": TARGET_ABI, "driver_version": TARGET_VERSION},
            "loaded_reported_version": reported, "reported_version_defaulted": defaulted,
            "module_identity": {"status": identity, "srcversion_match": src_match,
                                "build_id_match": build_match, "loaded_binary_sha256": None},
            "observed": snapshot, "blockers": blockers, "warnings": warnings,
            "limits": ["Matching srcversion/build ID is metadata correlation, not a measured hash of the loaded binary.",
                       "Library versions are inferred from resolved filenames; no library was loaded or executed. Cache/path selection does not cover arbitrary application RUNPATH or LD_PRELOAD.",
                       "Installed-module metadata does not inspect initramfs contents.",
                       "A ready result only means these metadata checks passed. Run tools/dev_health.sh pre and follow the hardware authorization rules before any bounded probe."]}


def main(argv=None):
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", type=Path, default=root / "kernel-open/nvidia_rs.ko", help="validated candidate module")
    parser.add_argument("--golden", type=Path, help="explicit stock 580.178.04 golden JSON")
    parser.add_argument("--libdir", type=Path, help="isolated intended loader directory containing both .so.1 entries")
    parser.add_argument("--json", action="store_true", help="print the read-only receipt as JSON")
    args = parser.parse_args(argv)
    report = evaluate(collect(args.module, args.golden, args.libdir))
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"CUDA preflight: {report['status']}")
        print(f"Boot: {report['observed']['boot_id']}; target: R580 / {TARGET_VERSION}")
        for item in report["blockers"]:
            print(f"BLOCK [{item['code']}]: {item['message']}\n  Next: {item['next_step']}")
        for warning in report["warnings"]:
            print(f"NOTICE: {warning}")
        print("No GPU node or library was opened. This is a metadata check; run dev_health.sh pre before a bounded hardware probe.")
    return 1 if report["blockers"] else 0


if __name__ == "__main__":
    sys.exit(main())
